"""rr_runner.pl (the mini side of rrun), run locally with /usr/bin/perl against a temp RR_ROOT.

Real git on a local bare repo; fake npm/npx/node/docker on RR_PATH that log their argv; the
JSON header + overlay tar + heartbeat are fed through stdin exactly as the laptop sends them.
"""
import fcntl
import io
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
from rd_fit import rd_fitlog  # noqa: E402
import rd_pool  # noqa: E402

RUNNER = os.path.join(rdmods.STAGE, "rr_runner.pl")
SLUG = "demo-repo.ab12"
PG1 = "a" * 64          # a full container id (cleanup forwards only full ids)
WT = "0123456789ab"

FAKE = r"""#!/bin/sh
printf '%%s\n' "$(basename "$0") $*" >> '%(log)s'
case "$(basename "$0") $1" in "npm ci"|"npx prisma") [ -n "$FAKE_NPM_FAIL" ] && { echo "npm ERR! boom" >&2; exit 3; } ;; esac
case "$(basename "$0") $1" in "npm ci") [ -n "$FAKE_ALLOC_MB" ] && /usr/bin/perl -e '$x = "a" x ($ARGV[0] << 20)' "$FAKE_ALLOC_MB" ;; esac
case "$(basename "$0") $1" in "npm ci") [ -n "$FAKE_BURN_CPU" ] && /usr/bin/perl -e '$t = (times)[0]; 1 while (times)[0] - $t < 1.5' ;; esac
case "$(basename "$0") $1" in
  "npm ci")
    if [ -n "$FAKE_EUSAGE" ]; then
      echo "npm error code EUSAGE" >&2
      echo "npm error \`npm ci\` can only install packages when your package.json and package-lock.json or npm-shrinkwrap.json are in sync." >&2
      exit 1
    fi
    if [ -n "$FAKE_PEER_EUSAGE" ]; then
      case " $* " in *" --legacy-peer-deps "*) ;; *) echo "npm error code EUSAGE" >&2; exit 1 ;; esac
    fi
    if [ -n "$FAKE_ERESOLVE" ]; then
      case " $* " in *" --legacy-peer-deps "*) ;; *) echo "npm ERR! code ERESOLVE" >&2; exit 1 ;; esac
    fi
    rm -rf node_modules && mkdir node_modules
    [ -n "$FAKE_RUN_SCRIPTS" ] && { "$0" run postinstall || exit $?; } ;;
  "npm install") rm -rf node_modules && mkdir node_modules; echo '{"rewritten":1}' > package-lock.json ;;
  "npm run")
    # FAKE_RUN_SCRIPTS: really run package.json's scripts.<name> (absent script = no-op, like npm)
    if [ -n "$FAKE_RUN_SCRIPTS" ]; then
      s=$(/usr/bin/perl -MJSON::PP -e 'local $/; open(my $f, "<", "package.json") or exit;
        my $p = JSON::PP->new->decode(<$f>); print $p->{scripts}{$ARGV[0]} // ""' "$2")
      [ -n "$s" ] && { /bin/sh -c "$s" || exit $?; }
    fi ;;
  "node -v") echo v20.0.0 ;;
  "docker ps") cat '%(dir)s/ps.out' 2>/dev/null ;;
  "docker port") cat '%(dir)s/port.out' 2>/dev/null ;;
esac
case "$(basename "$0") $*" in "docker "*" run "*" -d "*) echo cid123 ;; esac
case "$(basename "$0") $1" in "npm test"|"npm run"|"npm -s"|"npm --prefix")
  echo "cpu-env=${VITEST_MAX_WORKERS-}/${VITEST_MAX_THREADS-}/${VITEST_MAX_FORKS-}" ;; esac
exit 0
"""


# a command that burns ~1 s of CPU (runs.log cpu_s)
DEMAND = "$t = (times)[0]; 1 while (times)[0] - $t < 1"
# a command that holds about 200 MB for a second while it burns CPU (runs.log peak_mb)
HOLD200 = "$x = 'a' x (200 << 20); $t = (times)[0]; 1 while (times)[0] - $t < 1"
# a syscall that returns 0 and writes nothing: a wrong getrusage number / layout (RR_RUSAGE_NR)
SYNC_NR = "36" if sys.platform == "darwin" else "162"


def peak_of(line):
    return re.search(r" peak_mb=(\S+) wgate=\S+ placed=\S+ guess=\S+$", line).group(1)


def wgate_of(line):
    return re.search(r" wgate=(\S+) placed=\S+ guess=\S+$", line).group(1)


def tar_of(members):
    """members: list of (name, bytes | None for a dir | ("sym", target) | ("hard", target))."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for name, data in members:
            ti = tarfile.TarInfo(name)
            if data is None:
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                t.addfile(ti)
            elif isinstance(data, tuple):
                ti.type = tarfile.SYMTYPE if data[0] == "sym" else tarfile.LNKTYPE
                ti.linkname = data[1]
                t.addfile(ti)
            else:
                ti.size, ti.mode = len(data), 0o644
                t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def wfile(path, text):
    with open(path, "w") as f:
        f.write(text)


class Result:
    def __init__(self, rc, out, err):
        self.rc, self.out, self.err = rc, out, err


class RunnerTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="rr-", dir=rdmods.TEST_HOME)
        self.home = os.path.join(self.d, "home")
        self.root = os.path.join(self.d, "rr")
        self.bin = os.path.join(self.d, "bin")
        self.log = os.path.join(self.d, "calls.log")
        for p in (self.home, self.bin):
            os.makedirs(p)
        for name in ("npm", "npx", "node", "docker", "tmutil"):
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write(FAKE % {"log": self.log, "dir": self.d})
            os.chmod(p, 0o755)
        # a source repo -> bare repo under RR_ROOT/git (what the laptop's push produces)
        self.src = os.path.join(self.d, "src")
        os.makedirs(os.path.join(self.src, "prisma"))
        files = {".gitignore": "node_modules\n.env*\n", "package.json":
                 json.dumps({"dependencies": {"@prisma/client": "5"}}), "package-lock.json": "{}",
                 "prisma/schema.prisma": "model A {}", "del.txt": "x", "keep.txt": "k"}
        for n, c in files.items():
            with open(os.path.join(self.src, n), "w") as f:
                f.write(c)
        self.git("init", "-q", self.src)
        self.git("-C", self.src, "add", "-A")
        self.git("-C", self.src, "commit", "-qm", "init")
        self.sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        os.makedirs(os.path.join(self.root, "git"))
        self.git("clone", "-q", "--bare", self.src, os.path.join(self.root, "git", SLUG + ".git"))
        self.mirror = os.path.join(self.root, "w2", "%s-%s" % (SLUG, WT))

    def tearDown(self):
        shutil.rmtree(self.d, True)

    def env(self, **extra):
        kw = dict(RR_ROOT=self.root, RR_PATH=rdmods.safe_path(self.bin),
                  RR_REAL_DOCKER=os.path.join(self.bin, "docker"))
        kw.update(extra)
        return rdmods.child_env(self.home, self.bin, **kw)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                               "-c", "commit.gpgsign=false"] + list(args), env=self.env(),
                              check=True, capture_output=True, text=True).stdout

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def header(self, argv, **kw):
        h = {"nonce": uuid.uuid4().hex, "repo_slug": SLUG, "wt12": WT, "sha": self.sha,
             "relcwd": "", "argv": argv, "env": {}, "deleted": [], "stamps": {"dirs": [""]},
             "slots": 1, "wait_min": 1, "keep_containers_on_fail": True}
        h.update(kw)
        return h

    def run_runner(self, argv, tar=b"", action=None, timeout=30, go=True, env_extra=None, **kw):
        """Feed header + tar like the laptop; when `go`, answer "<nonce> READY" with "GO\\n" (the
        exactly-once handshake). `action(p)` runs after the frames are written."""
        h = self.header(argv, tar_len=len(tar), **kw)
        nonce = self.nonce = h["nonce"]      # (a local too: runs started at once from threads each keep theirs)
        js = json.dumps(h).encode()
        p = subprocess.Popen(["/usr/bin/perl", RUNNER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=self.env(**(env_extra or {})))
        outs, err = {}, []
        self.err_so_far = err
        ready = threading.Event()
        lock = threading.Lock()

        def read_err():
            tag = (nonce + " READY\n").encode()
            while True:
                b = os.read(p.stderr.fileno(), 65536)
                if not b:
                    break
                err.append(b)
                if tag in b"".join(err):
                    ready.set()
            ready.set()

        def answer_go():
            ready.wait()
            if go and p.poll() is None:
                try:
                    with lock:
                        p.stdin.write(b"GO\n")
                        p.stdin.flush()
                except (BrokenPipeError, ValueError, OSError):
                    pass
        readers = [threading.Thread(target=lambda: outs.__setitem__("out", p.stdout.read())),
                   threading.Thread(target=read_err), threading.Thread(target=answer_go)]
        try:
            with lock:
                p.stdin.write(b"%d\n" % len(js) + js + tar)
                p.stdin.flush()
        except BrokenPipeError:
            pass
        for t in readers:
            t.start()
        try:
            if action:
                action(p)
        except BrokenPipeError:
            pass
        rc = p.wait(timeout)
        for t in readers:
            t.join()
        p.stdout.close()
        p.stderr.close()
        try:
            p.stdin.close()
        except BrokenPipeError:
            pass
        return Result(rc, outs["out"].decode(), b"".join(err).decode())

    def wait_for(self, path, secs=10):
        end = time.time() + secs
        while not os.path.exists(path):
            self.assertLess(time.time(), end, "timed out waiting for " + path)
            time.sleep(0.05)

    # -------------------------------------------------------------------------------- basics
    def test_happy_path_argv_and_env_round_trip(self):
        args = ["a b", "q'\"", "line1\nline2", "$(echo hi)", "`id`", "*", ""]
        r = self.run_runner(["printf", "[%s]\\n"] + args)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(r.out, "".join("[%s]\n" % a for a in args))
        self.assertEqual(r.err.count("%s STARTED" % self.nonce), 1)
        r = self.run_runner(["/bin/sh", "-c", 'printf "%s|%s|%s" "$FOO" "$RRUN_REMOTE" "$PWD"'],
                            env={"FOO": "x y $(z) 'q'"})
        self.assertEqual(r.out, "x y $(z) 'q'|1|" + os.path.realpath(self.mirror))

    def test_rc_passes_through_and_relcwd(self):
        os.makedirs(os.path.join(self.src, "sub"))
        r = self.run_runner(["/bin/sh", "-c", "exit 7"])
        self.assertEqual(r.rc, 7)
        r = self.run_runner(["/bin/pwd"], relcwd="prisma")
        self.assertEqual(r.out.strip(), os.path.realpath(os.path.join(self.mirror, "prisma")))
        for bad in ("../x", "/etc", "a/../../b"):
            self.assertEqual(self.run_runner(["true"], relcwd=bad).rc, 65, bad)

    def test_spoofed_status_is_distinguishable(self):
        fake = uuid.uuid4().hex
        r = self.run_runner(["/bin/sh", "-c", 'echo "%s STARTED"; echo "%s STARTED" >&2; '
                             'echo "RRUN rc=0"; exit 3' % (fake, fake)])
        self.assertEqual(r.rc, 3)
        own = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce + " ")]
        self.assertRegex(own[0], r" SLOT \d+\.\d$")                    # the slot wait (route.log slot_s)
        self.assertEqual(own[1:], [self.nonce + " READY", self.nonce + " STARTED", self.nonce + " EXIT 3"])
        self.assertNotIn(self.nonce, r.out)

    def test_bad_header_fields_rejected(self):
        for kw in ({"repo_slug": "../x"}, {"wt12": ".."}, {"sha": "abc"}, {"nonce": "zz"},
                   {"argv": []}, {"argv": ["a\0b"]}, {"env": {"A B": "1"}}):
            argv = kw.pop("argv", ["true"])
            self.assertEqual(self.run_runner(argv, **kw).rc, 65, kw)
        self.assertFalse(os.path.exists(os.path.join(self.root, "w2")))

    def test_missing_bare_repo_is_a_clear_error(self):
        r = self.run_runner(["true"], repo_slug="nope")
        self.assertEqual(r.rc, 69)
        self.assertIn("bare repo", r.err)

    # ------------------------------------------------------------------------ heartbeat
    @unittest.skipUnless(sys.platform == "darwin", "the rrun runner runs on the macOS mini only (on Linux "
                         "the killed grandchild lingers as a zombie when PID 1 does not reap)")
    def test_stdin_eof_kills_child_and_grandchild(self):
        pids = os.path.join(self.d, "pids")
        script = 'sleep 60 & echo $! > %s.g; echo $$ > %s.c; sleep 60' % (pids, pids)
        tar = tar_of([(".env", b"SECRET=1\n")])

        def act(p):
            self.wait_for(pids + ".c")
            self.wait_for(pids + ".g")
            p.stdin.close()
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", script], tar=tar, action=act)
        self.assertLess(time.time() - t0, 15)
        self.assertEqual(r.rc, 128 + 15)
        for suffix in (".c", ".g"):
            with open(pids + suffix) as f:
                pid = int(f.read())
            deadline = time.time() + 5
            while time.time() < deadline:
                try:
                    os.kill(pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    break
            else:
                self.fail("pid %d (%s) survived" % (pid, suffix))
        self.assertFalse(os.path.exists(os.path.join(self.mirror, ".env")))

    def test_heartbeat_timeout_kills(self):
        r = self.run_runner(["sleep", "30"], hb_timeout=5, timeout=25)
        self.assertEqual(r.rc, 128 + 15)

    def test_int_line_forwards_sigint(self):
        ready = os.path.join(self.d, "ready")
        script = "trap 'echo GOT-INT; exit 9' INT; touch %s; sleep 30" % ready
        wfile(os.path.join(self.d, "ps.out"), "%s\n" % PG1)

        def act(p):
            self.wait_for(ready)
            p.stdin.write(b"..INT\n")
            p.stdin.flush()
        r = self.run_runner(["/bin/sh", "-c", script], action=act)
        self.assertEqual(r.rc, 9)
        self.assertIn("GOT-INT", r.out)
        self.assertIn("docker rm -f -v " + PG1, self.calls())   # interrupted => removed

    # -------------------------------------------------------------------------- overlay
    def test_overlay_written_env_files_0600_then_deleted(self):
        tar = tar_of([(".env", b"A=1\n"), ("apps", None), ("apps/.env.local", b"B=2\n"),
                      ("new dir/untracked [id].txt", b"u"), ("keep.txt", b"dirty")])
        r = self.run_runner(["/bin/sh", "-c", "python3 -c 'import os; [print(oct(os.stat(p).st_mode & 0o777)[2:]) for p in (\".env\", \"apps/.env.local\")]'; cat keep.txt "
                             "'new dir/untracked [id].txt'"], tar=tar)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(r.out, "600\n600\ndirtyu")
        self.assertFalse(os.path.exists(os.path.join(self.mirror, ".env")))
        self.assertFalse(os.path.exists(os.path.join(self.mirror, "apps/.env.local")))
        r = self.run_runner(["cat", "keep.txt"])   # checkout -f restores the tracked file
        self.assertEqual(r.out, "k")

    def test_overlay_symlink_dotdot_absolute_rejected(self):
        self.assertEqual(self.run_runner(["true"]).rc, 0)   # mirror exists
        outside = os.path.join(self.d, "outside-%s" % uuid.uuid4().hex)
        for bad in [("link", ("sym", "/etc/passwd")), ("hl", ("hard", "keep.txt")),
                    ("../escape.txt", b"x"), ("a/../../escape.txt", b"x"), (outside, b"x"),
                    (".git", b"gitdir: /tmp\n")]:
            r = self.run_runner(["true"], tar=tar_of([("good.txt", b"g"), bad]))
            self.assertEqual(r.rc, 65, (bad, r.err))
            self.assertFalse(os.path.lexists(os.path.join(self.mirror, "good.txt")), bad)
            self.assertFalse(os.path.lexists(os.path.join(self.mirror, "link")))
        self.assertFalse(os.path.exists(outside))
        self.assertFalse(os.path.exists(os.path.join(self.root, "w2", "escape.txt")))
        self.assertFalse(os.path.exists(os.path.join(self.root, "escape.txt")))

    def test_overlay_through_symlinked_dir_refused(self):
        os.symlink(self.d, os.path.join(self.src, "out"))
        self.git("-C", self.src, "add", "out")
        self.git("-C", self.src, "commit", "-qm", "link")
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"), "HEAD:refs/heads/x")
        self.sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        r = self.run_runner(["true"], tar=tar_of([("out/pwned.txt", b"x")]))
        self.assertEqual(r.rc, 65, r.err)
        self.assertFalse(os.path.exists(os.path.join(self.d, "pwned.txt")))
        open(os.path.join(self.d, "sentinel"), "w").close()
        r = self.run_runner(["true"], deleted=["out/sentinel"])
        self.assertEqual(r.rc, 65, r.err)
        self.assertTrue(os.path.exists(os.path.join(self.d, "sentinel")))   # not unlinked via the link

    def test_deleted_removed_and_validated(self):
        r = self.run_runner(["/bin/sh", "-c", "test -e del.txt; echo $?; test -e keep.txt; echo $?"],
                            deleted=["del.txt"])
        self.assertEqual(r.out, "1\n0\n")
        self.assertEqual(self.run_runner(["true"], deleted=["../keep.txt"]).rc, 65)
        self.assertEqual(self.run_runner(["true"], deleted=[".git"]).rc, 65)

    def test_a_folder_emptied_by_a_deleted_file_goes_too(self):
        # an uncommitted rename of a Prisma migration: its old, empty folder fails `migrate deploy` (P3015)
        for rel in ("mig/deep/old/m.sql", "mig/kept/m.sql", "mig/kept/n.sql"):
            os.makedirs(os.path.dirname(os.path.join(self.src, rel)), exist_ok=True)
            with open(os.path.join(self.src, rel), "w") as f:
                f.write("x")
        self.git("-C", self.src, "add", "mig")
        self.git("-C", self.src, "commit", "-qm", "migrations")
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"), "HEAD:refs/heads/x")
        self.sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        r = self.run_runner(["/bin/sh", "-c", "find mig | sort"], deleted=["mig/deep/old/m.sql", "mig/kept/m.sql"],
                            tar=tar_of([("mig/new/m.sql", b"x")]))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(r.out.split(), ["mig", "mig/kept", "mig/kept/n.sql", "mig/new", "mig/new/m.sql"])

    def test_read_only_leftovers_of_a_run_do_not_block_the_next_one(self):
        # Go writes its module cache read-only
        r = self.run_runner(["/bin/sh", "-c", "mkdir -p left/modcache/m@v1/sub outside && "
                             "touch left/modcache/m@v1/sub/f && ln -s ../outside left/link && "
                             "chmod 0500 left/modcache/m@v1/sub left/modcache/m@v1 left/modcache"])
        self.assertEqual(r.rc, 0, r.err)
        r = self.run_runner(["/bin/sh", "-c", "test -e left || echo gone"])
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(r.out, "gone\n")

    def test_git_clean_keeps_node_modules(self):
        r = self.run_runner(["/bin/sh", "-c", "mkdir -p node_modules/x && touch node_modules/x/f untracked.txt"])
        self.assertEqual(r.rc, 0, r.err)
        r = self.run_runner(["/bin/sh", "-c", "ls node_modules/x; test -e untracked.txt || echo gone"])
        self.assertEqual(r.out, "f\ngone\n")

    # ----------------------------------------------------------------------------- deps
    def test_deps_stamps(self):
        npm_ci = lambda: [c for c in self.calls() if c.startswith("npm ci")]          # noqa: E731
        gen = lambda: [c for c in self.calls() if c == "npx prisma generate"]        # noqa: E731
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertEqual((len(npm_ci()), len(gen())), (1, 1))
        self.assertEqual(npm_ci()[0], "npm ci --no-audit --no-fund")
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertEqual((len(npm_ci()), len(gen())), (1, 1))          # warm: nothing runs
        self.run_runner(["true"], tar=tar_of([("prisma/schema.prisma", b"model B {}")]))
        self.assertEqual((len(npm_ci()), len(gen())), (1, 2))          # schema only => generate
        self.run_runner(["true"], tar=tar_of([("package-lock.json", b'{"v":2}')]))
        self.assertEqual(len(npm_ci()), 2)                              # lockfile => npm ci

    @unittest.skipUnless(sys.platform == "darwin", "APFS cp -c is macOS only")
    def test_shared_store_clones_packages_into_a_new_mirror(self):
        """A second laptop worktree with the same lockfile gets node_modules as an APFS clone of the
        store entry the first install published - no npm ci, no prisma generate; a tampered entry is
        ignored (normal npm ci)."""
        npm_ci = lambda: [c for c in self.calls() if c.startswith("npm ci")]          # noqa: E731
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertEqual(len(npm_ci()), 1)
        store = os.path.join(self.root, "deps")
        entries = [e for e in os.listdir(store) if not e.startswith(".")]
        self.assertEqual(len(entries), 1, os.listdir(store))
        nm = os.path.join(store, entries[0], "node_modules")
        self.assertTrue(os.path.isfile(os.path.join(nm, ".rr-deps-stamp")))
        self.assertTrue(os.path.isfile(os.path.join(nm, ".rr-schema-stamp")))   # saved after generate
        installs = lambda: [c for c in self.calls() if c.startswith(("npm", "npx"))]  # noqa: E731
        calls0 = len(installs())
        r = self.run_runner(["/bin/sh", "-c", "test -f node_modules/.rr-schema-stamp && echo cloned"],
                            wt12="fedcba987654")
        self.assertEqual((r.rc, r.out), (0, "cloned\n"), r.err)
        self.assertIn("reused from the mini's shared store (no npm ci)", r.err)
        self.assertEqual(len(installs()), calls0)                       # neither npm ci nor generate
        with open(os.path.join(nm, ".rr-deps-stamp"), "w") as f:      # tampered / foreign entry
            f.write("bogus")
        r = self.run_runner(["true"], wt12="00000000beef")
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(len(npm_ci()), 2)
        self.assertNotIn("shared store", r.err)
        self.assertFalse([e for e in os.listdir(store) if e.startswith(".tmp-")])

    def test_monorepo_postinstall_generate_and_no_schema_skip(self):
        """dentall layout: server/ has its own lockfile and a postinstall that runs
        `prisma generate --schema ../prisma/schema.prisma`; there is no server/prisma."""
        post = lambda: [c for c in self.calls() if c == "npm run postinstall"]           # noqa: E731
        gen = lambda: [c for c in self.calls() if c == "npx prisma generate"]           # noqa: E731
        pkg = json.dumps({"dependencies": {"@prisma/client": "5"}, "scripts": {
            "postinstall": "prisma generate --schema ../prisma/schema.prisma --generator client"}}).encode()
        srv = [("server/package.json", pkg), ("server/package-lock.json", b"{}")]
        kw = {"relcwd": "server", "stamps": {"dirs": ["server"]}}
        r = self.run_runner(["true"], tar=tar_of(srv), **kw)
        self.assertEqual(r.rc, 0, r.err)
        # the schema's own package (the root) is set up too, first, and generates its client; server's
        # npm ci just ran its postinstall itself
        self.assertIn("(in ./)", r.err)
        self.assertEqual((post(), len(gen())), ([], 1))
        self.assertEqual(self.run_runner(["true"], tar=tar_of(srv), **kw).rc, 0)
        self.assertEqual((post(), len(gen())), ([], 1))  # warm
        self.run_runner(["true"], tar=tar_of(srv + [("prisma/schema.prisma", b"model C {}")]), **kw)
        self.assertEqual((len(post()), len(gen())), (1, 2))  # schema change -> both generate again
        # a prisma package with no schema anywhere it can find: nothing to generate, not a failure
        bare = [("server/package.json", json.dumps({"dependencies": {"@prisma/client": "5"}}).encode()),
                ("server/package-lock.json", b'{"v":3}')]
        before = len(gen())
        r = self.run_runner(["true"], tar=tar_of(bare), **kw)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(len(gen()), before)

    def test_the_root_packages_are_in_place_before_a_subfolder_postinstall_runs(self):
        """dentall 2026-12-24: the laptop sends dirs ["server", ""]. server's postinstall runs
        `prisma generate --schema ../prisma/schema.prisma`; with no root node_modules yet, Prisma
        installed @prisma/client into the root and rewrote the root package.json and lockfile."""
        check = 'test -d ../node_modules || exit 9'
        files = [("package.json", json.dumps({"dependencies": {"prisma": "6"}}).encode()),
                 ("package-lock.json", b'{"root":1}'),
                 ("server/package.json", json.dumps({"scripts": {"postinstall": check}}).encode()),
                 ("server/package-lock.json", b'{"server":1}')]
        r = self.run_runner(["true"], tar=tar_of(files), relcwd="",
                            stamps={"dirs": ["server", ""]}, env={"FAKE_RUN_SCRIPTS": "1"})
        self.assertEqual(r.rc, 0, r.err)

    def test_a_folder_that_generates_from_a_parent_schema_gets_the_parent_packages_first(self):
        """dentall server-only jobs: the laptop sends dirs ["server"]; server's postinstall generates from
        ../prisma/schema.prisma, so the root's packages (its @prisma/client) must be set up, first."""
        post = 'true prisma generate --schema ../prisma/schema.prisma; test -d ../node_modules || exit 9'
        files = [("package.json", json.dumps({"dependencies": {"@prisma/client": "6"}}).encode()),
                 ("package-lock.json", b'{"root":1}'),
                 ("prisma/schema.prisma", b"model A {}"),
                 ("server/package.json", json.dumps({"scripts": {"postinstall": post}}).encode()),
                 ("server/package-lock.json", b'{"server":1}')]
        r = self.run_runner(["true"], tar=tar_of(files), relcwd="server",
                            stamps={"dirs": ["server"]}, env={"FAKE_RUN_SCRIPTS": "1"})
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("(in ./)", r.err)

    def test_out_of_sync_lockfile_falls_back_to_npm_install(self):
        r = self.run_runner(["true"], env={"FAKE_EUSAGE": "1"})
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("out of sync", r.err)
        npm = [c for c in self.calls() if c.startswith(("npm ci", "npm install"))]
        self.assertEqual(npm, ["npm ci --no-audit --no-fund", "npm ci --no-audit --no-fund --legacy-peer-deps",
                               "npm install --no-audit --no-fund"])
        self.assertEqual(self.run_runner(["true"], env={"FAKE_EUSAGE": "1"}).rc, 0)
        self.assertEqual(len([c for c in self.calls() if c.startswith("npm ")]), 3)   # warm: no reinstall

    def test_the_command_sees_the_committed_lockfile_after_an_npm_install_fallback(self):
        before = self.run_runner(["cat", "package-lock.json"])
        r = self.run_runner(["cat", "package-lock.json"], env={"FAKE_EUSAGE": "1"},
                            stamps={"dirs": [""], "npm_args": ["--omit=optional"]})
        self.assertEqual((before.rc, r.rc), (0, 0), r.err)
        self.assertIn("npm install --no-audit --no-fund --omit=optional", self.calls())
        self.assertNotIn("rewritten", r.out)
        self.assertEqual(r.out, before.out)

    def test_a_peer_clash_reported_as_out_of_sync_installs_the_locked_packages(self):
        r = self.run_runner(["true"], env={"FAKE_PEER_EUSAGE": "1"})
        self.assertEqual(r.rc, 0, r.err)
        npm = [c for c in self.calls() if c.startswith(("npm ci", "npm install"))]
        self.assertEqual(npm, ["npm ci --no-audit --no-fund", "npm ci --no-audit --no-fund --legacy-peer-deps"])

    def test_eresolve_retries_with_legacy_peer_deps_and_remembers(self):
        r = self.run_runner(["true"], env={"FAKE_ERESOLVE": "1"})
        self.assertEqual(r.rc, 0, r.err)
        ci = [c for c in self.calls() if c.startswith("npm ci")]
        self.assertEqual(ci, ["npm ci --no-audit --no-fund", "npm ci --no-audit --no-fund --legacy-peer-deps"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "state", SLUG + ".legacy-peer-deps")))
        self.run_runner(["true"], env={"FAKE_ERESOLVE": "1"}, tar=tar_of([("package-lock.json", b"[]")]))
        ci = [c for c in self.calls() if c.startswith("npm ci")]
        self.assertEqual(ci[2:], ["npm ci --no-audit --no-fund --legacy-peer-deps"])

    # ----------------------------------------------------------------------------- slot
    def test_slot_busy_waits_then_73(self):
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0.who"), "w") as f:
            f.write("other-repo %d\n" % (time.time() - 42))
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            t0 = time.time()
            r = self.run_runner(["true"], wait_min=0.02)
        self.assertEqual(r.rc, 73)
        self.assertGreaterEqual(time.time() - t0, 1.0)
        lines = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce)]
        self.assertEqual(len(lines), 2, r.err)                     # never SLOT: no slot was taken
        self.assertRegex(lines[0], r" WAIT holder=other-repo age=4[2-4] busy=1 slots=1 ahead=0$")
        self.assertRegex(lines[1], r" BUSY 1\.\d$")                    # its slot wait (route.log slot_s)
        self.assertEqual(self.calls(), [])                          # nothing ran
        self.assertEqual(self.run_runner(["true"]).rc, 0)           # lock released => runs

    @unittest.skipUnless(sys.platform == "darwin", "mini memory sysctls are macOS only")
    def test_spare_slot_only_when_the_mini_has_room(self):
        """slots_base always; the extra slots only while memory/load allow (here: forced via limits)."""
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0.who"), "w") as f:
            f.write("other-repo %d\n" % time.time())
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            r = self.run_runner(["true"], wait_min=0.02, slots=2, slots_base=1,
                                spare_min_free_pct=101)                 # never "room"
            self.assertEqual(r.rc, 73, r.err)
            r = self.run_runner(["true"], wait_min=0.02, slots=2, slots_base=1,
                                spare_min_free_pct=0, spare_max_load=1000)
            self.assertEqual(r.rc, 0, r.err)        # slot 0 is held: it ran in spare slot 1

    def test_spare_slot_linux_proc_readings(self):
        """Linux server: free level = MemAvailable/MemTotal*100, load from loadavg, ncpu from cpuinfo
        (fake /proc via RR_PROC; RR_OS=linux selects the branch on any host)."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "meminfo"), "MemTotal:       16000000 kB\nMemFree: 1 kB\nMemAvailable:   8000000 kB\n")
        wfile(os.path.join(proc, "loadavg"), "2.00 1.00 1.00 1/100 1\n")
        wfile(os.path.join(proc, "cpuinfo"), "processor\t: 0\nmodel: x\n\nprocessor\t: 1\nmodel: x\n")
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0.who"), "w") as f:
            f.write("other-repo %d\n" % time.time())
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            kw = dict(RR_OS="linux", RR_PROC=proc)
            # free 50%, load 2.0/2 cpu = 1.0
            r = self.run_runner(["true"], wait_min=0.02, slots=2, slots_base=1,
                                spare_min_free_pct=51, spare_max_load=1.5, env_extra=kw)
            self.assertEqual(r.rc, 73, r.err)
            r = self.run_runner(["true"], wait_min=0.02, slots=2, slots_base=1,
                                spare_min_free_pct=50, spare_max_load=0.9, env_extra=kw)
            self.assertEqual(r.rc, 73, r.err)
            r = self.run_runner(["true"], wait_min=0.02, slots=2, slots_base=1,
                                spare_min_free_pct=50, spare_max_load=1.0, env_extra=kw)
            self.assertEqual(r.rc, 0, r.err)

    def spare_env(self):
        """A fake Linux /proc with plenty of room (free 50 %, load 0.1 on 2 CPUs): spare_room says yes."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc, exist_ok=True)
        wfile(os.path.join(proc, "meminfo"), "MemTotal:       16000000 kB\nMemAvailable:   8000000 kB\n")
        wfile(os.path.join(proc, "loadavg"), "0.10 0.10 0.10 1/100 1\n")
        wfile(os.path.join(proc, "cpuinfo"), "processor\t: 0\n\nprocessor\t: 1\n")
        os.makedirs(os.path.join(self.root, "slots"), exist_ok=True)
        return dict(RR_OS="linux", RR_PROC=proc)

    def spare_stamp(self, busy, age):
        f = os.path.join(self.root, "slots", ".spare_last")
        wfile(f, "%s\n" % busy)
        t = time.time() - age
        os.utime(f, (t, t))
        return f

    def test_spare_growth_gap_refill_yes_growth_no(self):
        """2026-11-25 spare slots grow one at a time: inside spare_gap_s of the last growth (slots/.spare_last:
        the busy count then, its mtime) a spare slot is only a REFILL up to that count - let in, the stamp
        untouched (steady turnover never moves the gap); a GROWTH past it waits. After the gap the next spare
        admission grows and stamps (now, its busy count); gap 0 = off; an unreadable stamp = no gap."""
        kw = self.spare_env()
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)                    # base slot 0 held: busy 1, a spare slot = busy 2
            run = lambda **h: self.run_runner(["true"], wait_min=0.02, slots=3, slots_base=1, env_extra=kw, **h)
            f = self.spare_stamp(1, 5)                        # grew to 1 five s ago: busy 2 would be growth
            self.assertEqual(run().rc, 73)
            self.assertEqual(run(spare_gap_s=4).rc, 0)        # the gap (4 s) is over: it grows...
            with open(f) as fh:
                self.assertEqual(fh.read(), "2\n")            # ...and stamps busy 2, now
            self.assertLess(time.time() - os.stat(f).st_mtime, 5)
            f = self.spare_stamp(2, 10)                       # refill: busy 2 <= the stamped 2
            m0 = os.stat(f).st_mtime
            self.assertEqual(run().rc, 0)
            self.assertEqual(os.stat(f).st_mtime, m0)         # a refill never re-stamps
            with open(f) as fh:
                self.assertEqual(fh.read(), "2\n")
            f = self.spare_stamp(1, 0)
            self.assertEqual(run(spare_gap_s=0).rc, 0)        # 0 = off: today's behaviour, no stamp written
            with open(f) as fh:
                self.assertEqual(fh.read(), "1\n")
            wfile(f, "garbage\n")                             # unreadable stamp = no gap (fail safe)
            self.assertEqual(run().rc, 0)
            with open(f) as fh:
                self.assertEqual(fh.read(), "2\n")
            os.unlink(f)
            os.symlink(os.path.join(self.d, "elsewhere"), f)  # a planted symlink: no gap, replaced, never followed
            self.assertEqual(run().rc, 0)
            self.assertFalse(os.path.islink(f))
            self.assertFalse(os.path.exists(os.path.join(self.d, "elsewhere")))
            os.unlink(f)
            os.mkfifo(f)                                      # a planted FIFO: never blocks, = no gap
            t0 = time.time()
            self.assertEqual(run().rc, 0)
            self.assertLess(time.time() - t0, 10)

    def test_a_held_spare_lock_never_outlasts_the_queue_deadline(self):
        """Round-2 fix: slots/.spare_lock is never waited for unbounded (tested code can hold it): a runner
        that needs a spare slot retries it briefly, then waits like any queued run and ends BUSY (73) at its
        deadline. A FIFO .who / wait file on the way never hangs it either."""
        kw = self.spare_env()
        slots = os.path.join(self.root, "slots")
        os.mkfifo(os.path.join(slots, "0.who"))
        os.makedirs(os.path.join(self.root, "wait"), exist_ok=True)
        os.mkfifo(os.path.join(self.root, "wait", "1"))                      # pid 1: alive, never ours
        with open(os.path.join(slots, "0"), "a") as lk, open(os.path.join(slots, ".spare_lock"), "a") as sl:
            fcntl.flock(lk, fcntl.LOCK_EX)
            fcntl.flock(sl, fcntl.LOCK_EX)
            t0 = time.time()
            r = self.run_runner(["true"], wait_min=0.03, slots=3, slots_base=1, env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 10)
        self.assertRegex(r.err, re.escape(self.nonce) + r" BUSY \d+\.\d$")
        self.assertEqual(self.calls(), [])

    def test_spare_recheck_counts_again_once_the_spare_slot_is_ours(self):
        """Round-1 fix: a base admission (never under the spare lock) can land between spare_gate's count and
        the spare flock. spare_recheck recounts with the slot ours: a refill now over the stamped count gives
        it back (0); a growth stamps the real count. (The subs run alone, cut from rr_runner.pl.)"""
        with open(RUNNER) as f:
            src = f.read()
        subs = [re.search(r"^sub slot_held .*$", src, re.M).group(0),
                re.search(r"^sub spare_recheck \{.*?^\}", src, re.M | re.S).group(0)]
        d = os.path.join(self.d, "slots-rc")
        os.makedirs(d)
        held = []
        for i in (0, 1):                                   # base slot 0 + a base admission that landed (1)
            fh = open(os.path.join(d, str(i)), "a")
            fcntl.flock(fh, fcntl.LOCK_EX)
            held.append(fh)
        self.addCleanup(lambda: [h.close() for h in held])
        pl = ("use strict; use warnings; use Fcntl qw(:flock O_RDONLY O_RDWR O_CREAT O_NOFOLLOW O_NONBLOCK);\n"
              + "\n".join(subs) + "\n"
              + 'my $d = shift; my $me; sysopen($me, "$d/2", O_RDWR | O_CREAT) && flock($me, LOCK_EX) or die;\n'
              + "for my $sg ({mark => 2}, {mark => 3}, {grow => 2}, {}) {\n"
              + '    my $ok = spare_recheck($d, 3, $sg); print "$ok:", $sg->{grow} // "-", "\\n" }\n')
        p = subprocess.run(["/usr/bin/perl", "-e", pl, d], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(), ["0:-", "1:-", "1:3", "1:-"])

    def test_spare_growth_two_runners_at_once_one_spare_slot(self):
        """The burst case: two runs arrive at once with the base slot held and no stamp - one grows into a
        spare slot (and stamps), the other's growth waits for the gap (here: until its wait runs out)."""
        kw = self.spare_env()
        out = {}
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)

            def go(k):
                out[k] = self.run_runner(["sleep", "3"], wait_min=0.04, slots=3, slots_base=1, env_extra=kw).rc
            ts = [threading.Thread(target=go, args=(k,)) for k in (1, 2)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual(sorted(out.values()), [0, 73], out)
        with open(os.path.join(self.root, "slots", ".spare_last")) as fh:
            self.assertEqual(fh.read(), "2\n")

    def test_move_in_the_slot_wait_ends_it_and_after_the_slot_is_ignored(self):
        """2026-11-25: the runner arbitrates a MOVE against its slot. Read during the slot wait (the link
        still open), it ends the run at once: "MOVED <s>" (the wait here, route.log mvwait_s), exit 73,
        runs.log `moved`. Read once a slot is taken it changes nothing: SLOT went out first, the client
        stays, GO follows and the command runs."""
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)

            def move(p):
                end = time.time() + 10
                while time.time() < end and b" WAIT " not in b"".join(self.err_so_far):
                    time.sleep(0.05)
                time.sleep(1.2)
                p.stdin.write(b"MOVE\n")                    # stdin stays open: the runner decides
                p.stdin.flush()
            t0 = time.time()
            r = self.run_runner(["true"], slots=1, wait_min=1, action=move)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 15)              # not the whole wait_min
        m = re.search(re.escape(self.nonce) + r" MOVED (\d+\.\d)$", r.err, re.M)
        self.assertTrue(m, r.err)
        self.assertGreaterEqual(float(m.group(1)), 1.0)
        self.assertNotIn(self.nonce + " SLOT", r.err)
        self.assertIn("outcome=moved ", self.runs_log()[-1])
        self.assertIn("exit_reason=moved ", self.runs_log()[-1])
        self.assertEqual(self.calls(), [])

        def late_move(p):
            p.stdin.write(b"MOVE\n")                        # the slot was free: taken before this is read
            p.stdin.flush()
        r = self.run_runner(["sh", "-c", "echo ran"], slots=1, action=late_move)
        self.assertEqual((r.rc, r.out), (0, "ran\n"), r.err)
        self.assertNotIn(" MOVED ", r.err)
        self.assertIn("outcome=rc=0 ", self.runs_log()[-1])

        def move_then_leave(p):                             # round-1 fix: MOVE after SLOT, then the link drops
            end = time.time() + 10
            while time.time() < end and b" SLOT " not in b"".join(self.err_so_far):
                time.sleep(0.05)
            p.stdin.write(b"MOVE\n")
            p.stdin.flush()
            p.stdin.close()
        r = self.run_runner(["true"], slots=1, go=False, action=move_then_leave)
        self.assertNotIn(" MOVED ", r.err)
        self.assertIn("outcome=abandoned-setup ", self.runs_log()[-1])          # never a `moved` without MOVED
        self.assertNotIn("exit_reason=moved", self.runs_log()[-1])

    # -------------------------------------------------------------- client heartbeats and push priority

    def beating(self, p, secs=20):
        """The laptop's heartbeat, far more often than hb_timeout, until the runner ends."""
        end = time.time() + secs
        while p.poll() is None and time.time() < end:
            p.stdin.write(b".")
            p.stdin.flush()
            time.sleep(0.1)

    def slow_git(self):
        """A git that takes 3 s once: a prepare step that does not read the laptop's stream (a big
        node_modules copy is one: 96 s on dell1)."""
        mark = os.path.join(self.d, "slow-git-done")
        wfile(os.path.join(self.bin, "git"),
              '#!/bin/sh\ncase " $* " in *" checkout "*) [ -e %s ] || { : > %s; sleep 3; } ;; esac\n'
              'exec %s "$@"\n' % (mark, mark, shutil.which("git")))
        os.chmod(os.path.join(self.bin, "git"), 0o755)
        return mark

    def test_a_long_prepare_step_never_reads_as_a_lost_laptop(self):
        for stamps in ({"dirs": [""]}, {"dirs": []}):     # then an npm step (supervise) / GO (await_go)
            mark = self.slow_git()
            r = self.run_runner(["sh", "-c", "echo ran"], hb_timeout=2, stamps=stamps, action=self.beating)
            self.assertEqual((r.rc, r.out), (0, "ran\n"), r.err)
            self.assertTrue(os.path.exists(mark), "the slow step never ran")
            os.unlink(mark)

    def holding(self, *names):
        """flock slot files as other runs would; -> the open files (close = release)."""
        os.makedirs(os.path.join(self.root, "slots"), exist_ok=True)
        out = []
        for n in names:
            lk = open(os.path.join(self.root, "slots", n), "a")
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.addCleanup(lk.close)
            out.append(lk)
        return out

    def holding_file(self, path, text):
        lk = open(path, "w")
        lk.write(text)
        lk.flush()
        fcntl.flock(lk, fcntl.LOCK_EX)
        self.addCleanup(lk.close)
        return [lk]

    def waiters(self):
        d = os.path.join(self.root, "wait")
        return [n for n in (os.listdir(d) if os.path.isdir(d) else []) if n.isdigit()]

    def background(self, argv, **kw):
        out = []
        t = threading.Thread(target=lambda: out.append(self.run_runner(argv, stamps={"dirs": []}, **kw)))
        t.start()
        return t, out

    def wait_until(self, what, secs=15):
        end = time.time() + secs
        while not what():
            self.assertLess(time.time(), end, "timed out")
            time.sleep(0.05)

    def test_a_push_job_runs_ahead_of_ordinary_jobs_on_the_cpu(self):
        """An ordinary job runs at nice 4 (everything it starts inherits it), a push job at the runner's own
        niceness: on a crowded worker the push gets the CPU first and nothing has to stop or sit idle."""
        me = os.getpriority(os.PRIO_PROCESS, 0)
        show = ["sh", "-c", "ps -o nice= -p $$"]
        r = self.run_runner(show, stamps={"dirs": []})
        self.assertEqual((r.rc, int(r.out)), (0, max(me, 4)), r.err)
        r = self.run_runner(show, stamps={"dirs": []}, priority=1)
        self.assertEqual((r.rc, int(r.out)), (0, me), r.err)

    def test_a_push_job_gets_the_freed_slot_before_earlier_waiters(self):
        order = os.path.join(self.d, "order")
        held, = self.holding("0")
        mark = lambda who: ["sh", "-c", "echo %s >> %s; sleep 0.5" % (who, order)]
        other, o = self.background(mark("other"), wait_every=0.1)     # polls 10x as often as the push
        self.wait_until(lambda: len(self.waiters()) == 1)
        push, p = self.background(mark("push"), priority=1)
        self.wait_until(lambda: len(self.waiters()) == 2)
        time.sleep(1.5)
        held.close()
        push.join(30)
        other.join(30)
        self.assertEqual((o[0].rc, p[0].rc), (0, 0), o[0].err + p[0].err)
        with open(order) as f:
            self.assertEqual(f.read().split(), ["push", "other"])
        self.assertIn(" gate=push", o[0].err)

    def test_a_freed_slot_goes_to_the_oldest_waiter(self):
        order = os.path.join(self.d, "order")
        held, = self.holding("0")
        mark = lambda who: ["sh", "-c", "echo %s >> %s; sleep 0.5" % (who, order)]
        runs = []
        for i, who in enumerate(("first", "second", "third")):
            # the later a run came, the more often it looks
            runs.append(self.background(mark(who), wait_every=(5, 0.3, 0.05)[i]))
            self.wait_until(lambda: len(self.waiters()) == i + 1)
        time.sleep(0.5)
        held.close()
        for t, _ in runs:
            t.join(40)
        self.assertEqual([o[0].rc for _, o in runs], [0, 0, 0], [o[0].err for _, o in runs])
        with open(order) as f:
            self.assertEqual(f.read().split(), ["first", "second", "third"])

    def browser_line(self, slots, holders):
        """The order in which an earlier ordinary job and a later browser job start once slot 0 frees."""
        order = os.path.join(self.d, "order")
        held = self.holding(*map(str, range(slots)))
        for i in holders:
            wfile(os.path.join(self.root, "slots", "%d.own" % i), "id=x\tlabel=ab\tkind=browser\tcmd=true\n")
        mark = lambda who: ["sh", "-c", "echo %s >> %s; sleep 0.5" % (who, order)]
        runs = []
        for i, cls in enumerate(("normal", "browser")):
            runs.append(self.background(mark(cls), cls=cls, slots=slots, wait_every=0.1))
            self.wait_until(lambda: len(self.waiters()) == i + 1)
        time.sleep(0.5)
        held[0].close()
        for t, _ in runs:
            t.join(40)
        for h in held[1:]:
            h.close()
        self.assertEqual([o[0].rc for _, o in runs], [0, 0], [o[0].err for _, o in runs])
        with open(order) as f:
            return f.read().split()

    def test_a_browser_job_gets_the_freed_slot_before_earlier_ordinary_jobs(self):
        self.assertEqual(self.browser_line(1, ()), ["browser", "normal"])

    def test_browser_jobs_go_first_only_while_they_hold_less_than_half_of_the_slots(self):
        self.assertEqual(self.browser_line(4, (1,)), ["browser", "normal"])
        os.unlink(os.path.join(self.d, "order"))
        self.assertEqual(self.browser_line(4, (1, 2)), ["normal", "browser"])

    def line_order(self, short_first, jobs):
        """Runs started one after the other as (name, guess, seconds already waited) -> the names in the order they ran."""
        order = os.path.join(self.d, "order")
        held, = self.holding("0")
        runs = []
        for i, (who, guess, waited) in enumerate(jobs):
            runs.append(self.background(["sh", "-c", "echo %s >> %s; sleep 0.5" % (who, order)], wait_every=0.1, cls="normal",
                                        queued_s=waited, **dict({"guess": guess} if guess else {},
                                                                **({"short_first": 1} if short_first else {}))))
            self.wait_until(lambda: len(self.waiters()) == i + 1)
        time.sleep(0.5)
        held.close()
        for t, _ in runs:
            t.join(60)
        self.assertEqual([o[0].rc for _, o in runs], [0] * len(jobs), [o[0].err for _, o in runs])
        with open(order) as f:
            got = f.read().split()
        os.unlink(order)
        return got

    def test_the_line_is_oldest_first_unless_the_machine_puts_short_jobs_first(self):
        jobs = [("long", "900.0/900.0", 60), ("unknown", None, 0), ("short", "10.0/10.0", 0)]
        self.assertEqual(self.line_order(False, jobs), ["long", "unknown", "short"])
        self.assertEqual(self.line_order(True, jobs), ["short", "unknown", "long"])

    def test_waiting_brings_a_long_job_before_newer_short_ones(self):
        self.assertEqual(self.line_order(True, [("short", "10.0/10.0", 0), ("long", "900.0/900.0", 3600)]), ["long", "short"])
        # a job of many hours stands as one of 30 min: about 1.7 h of waiting beats any short one
        self.assertEqual(self.line_order(True, [("short", "10.0/10.0", 0), ("huge", "30000.0/9.0", 6100)]), ["huge", "short"])

    def test_a_new_run_leaves_a_free_slot_to_a_waiter_only_for_a_moment(self):
        os.makedirs(os.path.join(self.root, "wait"))
        wfile(os.path.join(self.root, "wait", str(os.getpid())), "%.3f\n" % (time.time() - 60))   # never takes it
        r = self.run_runner(["true"], stamps={"dirs": []})
        self.assertEqual(r.rc, 0, r.err)
        waited = float(re.search(r" SLOT (\d+\.\d)", r.err).group(1))
        self.assertGreaterEqual(waited, 1.4)
        self.assertLess(waited, 5)

    def test_a_waiting_line_that_cannot_be_written_never_stops_a_run(self):
        d = os.path.join(self.root, "wait")
        os.makedirs(d)
        os.chmod(d, 0o500)
        try:
            r = self.run_runner(["true"], stamps={"dirs": []})
        finally:
            os.chmod(d, 0o700)
        self.assertEqual(r.rc, 0, r.err)

    def test_a_waiting_run_names_its_repo(self):
        """rd-tune keeps the git store of a repo a waiting run names, also after a push wrote its word."""
        for extra, before in ((dict(guess="12.5/10.0"), " guess=12.5 "), (dict(cls="browser"), " browser "),
                              (dict(priority=1), " all ")):
            lk, = self.holding("0")
            run, p = self.background(["true"], wait_min=0.05, **extra)
            self.wait_until(lambda: self.waiters())
            time.sleep(1)
            with open(os.path.join(self.root, "wait", self.waiters()[0])) as f:
                first = f.readline()
            run.join(30)
            lk.close()
            self.assertIn(before, first)
            self.assertRegex(first, r" repo=%s$" % re.escape(SLUG))
            self.assertEqual(p[0].rc, 73, p[0].err)

    def test_a_push_waiting_for_a_heavy_slot_holds_back_heavy_jobs_only(self):
        big = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(64 << 20))
        hv = dict(slots=3, heavy_slots=1, cls="heavy", env_extra=big)
        holder, heavy = self.holding("0", "heavy-0")
        push, p = self.background(["true"], priority=1, **hv)
        self.wait_until(lambda: self.waiters())
        time.sleep(0.5)
        r = self.run_runner(["true"], slots=3, heavy_slots=1, cls="normal", env_extra=big, wait_min=0.05,
                            stamps={"dirs": []})
        self.assertEqual(r.rc, 0, r.err)                         # slots 1 and 2 are free for it
        heavy.close()
        holder.close()
        push.join(30)
        self.assertEqual(p[0].rc, 0, p[0].err)

    def test_a_heavy_push_holds_back_heavy_jobs_only_while_every_heavy_lock_is_held(self):
        """Lighter jobs keep running beside a push that waits for the heavy lock, however full the general
        slots are; with a heavy lock free, everything is left to the push."""
        big = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(64 << 20))
        closed = dict(slots_base=1, spare_min_free_pct=101)
        for held, shape, word in ((("0", "heavy-0"), dict(), "heavy"),
                                  (("0", "heavy-0"), closed, "heavy"),
                                  (("0",), dict(slots=1), "all")):
            locks = self.holding(*held)
            push, p = self.background(["true"], priority=1, heavy_slots=1, cls="heavy", env_extra=big,
                                      wait_min=0.1, **dict(dict(slots=3), **shape))
            self.wait_until(lambda: self.waiters())
            time.sleep(1.5)
            with open(os.path.join(self.root, "wait", self.waiters()[0])) as f:
                self.assertEqual(f.read().split()[1], word, (held, shape))
            push.join(30)
            self.assertEqual(p[0].rc, 73, p[0].err)
            for lk in locks:
                lk.close()

    def test_a_slot_freed_while_a_push_is_trying_stays_the_pushs(self):
        """The push's try and what it then says are two moments: a slot that frees between them must not be
        open to the others."""
        with open(RUNNER) as f:
            src = f.read()
        hook = ('        { my $t = "$ENV{RR_TEST_STEP}.%s"; if ($ENV{RR_TEST_STEP} && !-e "$t.at") {\n'
                '            open my $m, ">", "$t.at"; close $m;\n'
                '            for (1 .. 400) { last if -e "$t.go"; select undef, undef, undef, 0.05 } } }\n')
        for anchor, step in (("        $wgate = $behind ? 'push'", "tried"), ("        pump($nap);    # EOF", "nap")):
            self.assertEqual(src.count(anchor), 1, anchor)
            src = src.replace(anchor, hook % step + anchor)
        stepped, at = os.path.join(self.d, "rr_runner_stepped.pl"), os.path.join(self.d, "step")
        wfile(stepped, src)
        lk, = self.holding("0")
        with mock.patch.dict(globals(), {"RUNNER": stepped}):
            push, p = self.background(["true"], priority=1, env_extra={"RR_TEST_STEP": at})
            self.wait_until(lambda: os.path.exists(at + ".tried.at"))
            lk.close()                                                  # frees after the try, before the word
            wfile(at + ".tried.go", "")
            self.wait_until(lambda: os.path.exists(at + ".nap.at"))
            with open(os.path.join(self.root, "wait", self.waiters()[0])) as f:
                self.assertEqual(f.read().split()[1], "all")
            wfile(at + ".nap.go", "")
            push.join(30)
        self.assertEqual(p[0].rc, 0, p[0].err)

    def test_a_push_that_no_running_job_blocks_holds_nobody_back(self):
        """Nothing runs, the push waits for memory alone: holding others back would help nobody."""
        small = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(8 << 20))    # 8 GB, 4 free
        push, p = self.background(["true"], priority=1, need_gb=6, wait_min=0.15, env_extra=small)
        self.wait_until(lambda: self.waiters())
        time.sleep(1.5)
        r = self.run_runner(["true"], wait_min=0.05, stamps={"dirs": []}, env_extra=small)
        self.assertEqual(r.rc, 0, r.err)
        push.join(30)
        self.assertEqual(p[0].rc, 73, p[0].err)

    def test_a_push_that_starts_waiting_after_the_check_still_gets_the_slot(self):
        """A runner's look for a push and its lock are two moments: the push may begin to wait between them."""
        os.makedirs(os.path.join(self.root, "wait"))
        mine = os.path.join(self.root, "wait", "%d" % os.getpid())
        with open(RUNNER) as f:
            src = f.read()
        hook = "            my $fh = open_nofollow(\"$dir/$i\", O_RDWR);\n"
        self.assertEqual(src.count(hook), 1)
        late = src.replace(hook, "            sleep 2 if $ENV{RR_TEST_PAUSE};\n" + hook)
        paused = os.path.join(self.d, "rr_runner_paused.pl")
        wfile(paused, late)
        with mock.patch.dict(globals(), {"RUNNER": paused}):
            t, out = self.background(["true"], wait_min=0.1, env_extra={"RR_TEST_PAUSE": "1"})
            self.wait_until(lambda: os.path.exists(os.path.join(self.root, "slots")))
            time.sleep(0.7)                                             # it has looked, not yet locked
            self.holding_file(mine, "1.000 all  \n")
            t.join(40)
        self.assertEqual(out[0].rc, 73, out[0].err)

    def test_only_a_live_push_waiter_holds_others_back(self):
        """A runner that was killed leaves its file unlocked: it holds nobody; a second push job is never held."""
        os.makedirs(os.path.join(self.root, "wait"))
        mine = os.path.join(self.root, "wait", "%d" % os.getpid())
        other = lambda **kw: self.run_runner(["true"], wait_min=0.02, stamps={"dirs": []}, **kw).rc  # noqa: E731
        wfile(mine, "1.000 all  \n")
        self.assertEqual(other(), 0)
        lk, = self.holding_file(mine, "1.000 all  \n")
        self.assertEqual(other(), 73)
        self.assertEqual(other(priority=1), 0)
        lk.close()
        self.assertEqual(other(), 0)

    def test_slots_cap_file_lowers_the_slot_count(self):
        """~/rr/slots.cap (rd-tune) caps `slots`; 0 drains the worker (refused at once)."""
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.run_runner(["true"], slots=2).rc, 0)        # slot 1 is free
            wfile(os.path.join(self.root, "slots.cap"), "1\n")
            r = self.run_runner(["true"], slots=2, wait_min=0.02)
            self.assertEqual(r.rc, 73, r.err)
        os.unlink(os.path.join(self.root, "slots.cap"))
        os.symlink(os.path.join(self.d, "nowhere"), os.path.join(self.root, "slots.cap"))
        self.assertEqual(self.run_runner(["true"]).rc, 0)                     # a planted link: ignored
        os.unlink(os.path.join(self.root, "slots.cap"))
        for bad in ("garbage\n", "1" * 65 + "\n", "2 extra\n"):             # round-3: fail closed, never "no cap"
            wfile(os.path.join(self.root, "slots.cap"), bad)
            self.assertEqual(self.run_runner(["true"], wait_min=0.02).rc, 73, bad)
        os.unlink(os.path.join(self.root, "slots.cap"))
        os.mkfifo(os.path.join(self.root, "slots.cap"))                     # a FIFO: never hangs, admits nothing
        self.assertEqual(self.run_runner(["true"], wait_min=0.02).rc, 73)

    def test_slots_cap_zero_refuses_at_once_like_share_off(self):
        """A drained worker (rd-doctor: slots.cap 0) is closed until the doctor reopens it, not full for a
        moment: the runner answers UNAVAIL drained and 73 without waiting out the job's whole wait, even with
        a free slot; a cap of 1 or the header's conc_max alone keep the slot wait."""
        os.makedirs(os.path.join(self.root, "slots"))
        wfile(os.path.join(self.root, "slots.cap"), "0\n")
        t0 = time.time()
        r = self.run_runner(["true"], slots=2, wait_min=5)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 10)                       # no slot wait
        self.assertIn("%s UNAVAIL drained" % self.nonce, r.err)
        self.assertIn("drained by its doctor", r.err)
        self.assertNotIn(" WAIT ", r.err)
        self.assertEqual(self.calls(), [])                          # nothing prepared or run
        self.assertIn("exit_reason=refused", self.runs_log()[-1])
        wfile(os.path.join(self.root, "slots.cap"), "1\n")
        self.assertEqual(self.run_runner(["true"], slots=2).rc, 0)
        os.unlink(os.path.join(self.root, "slots.cap"))
        self.assertEqual(self.run_runner(["true"], slots=2, conc_max=1).rc, 0)

    def test_a_filler_job_runs_only_while_the_browser_machine_is_unused(self):
        """header filler: refused at once while a slot is held, a run waits or an agent's browser is open;
        a browser job there is not held back by any of them."""
        slots, wait, run = (os.path.join(self.root, "slots"), os.path.join(self.root, "wait"), os.path.join(self.d, "run"))
        os.makedirs(slots), os.makedirs(wait), os.makedirs(run)
        env = {"RR_TEST": "1", "RR_BROWSER_RUN": run}

        def filler():
            return self.run_runner(["true"], slots=2, filler=1, wait_min=1, env_extra=env)
        self.assertEqual(filler().rc, 0)

        def refused():
            t0 = time.time()
            r = filler()
            self.assertEqual(r.rc, 73, r.err)
            self.assertLess(time.time() - t0, 10)
            self.assertIn("%s UNAVAIL browser" % self.nonce, r.err)
        with open(os.path.join(slots, "1"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            refused()
            self.assertEqual(self.run_runner(["true"], slots=2, env_extra=env).rc, 0)
        wfile(os.path.join(wait, str(os.getpid())), "%d\n" % time.time())
        refused()
        os.unlink(os.path.join(wait, str(os.getpid())))
        wfile(os.path.join(wait, "999999"), "1\n")          # its run is gone
        self.assertEqual(filler().rc, 0)
        os.makedirs(os.path.join(run, "chrome-devtools-mcp-abc"))
        wfile(os.path.join(run, "chrome-devtools-mcp-abc", "server.sock"), "")
        refused()

    def test_an_open_agent_browser_takes_the_place_of_one_heavy_job_and_gives_it_back(self):
        slots, run = os.path.join(self.root, "slots"), os.path.join(self.d, "run")
        sock = os.path.join(run, "chrome-devtools-mcp-abc", "server.sock")
        os.makedirs(slots), os.makedirs(os.path.dirname(sock))
        env = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(64 << 20), RR_BROWSER_RUN=run)

        def heavy(n):
            return self.run_runner(["true"], slots=4, heavy_slots=n, cls="heavy", wait_min=0.02, env_extra=env).rc
        with open(os.path.join(slots, "heavy-0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(heavy(2), 0)
            wfile(sock, "")
            self.assertEqual(heavy(2), 73)
            self.assertEqual(heavy(3), 0)
            os.unlink(sock)
            self.assertEqual(heavy(2), 0)
        wfile(sock, "")
        self.assertEqual(heavy(1), 0)                       # never the last one

    def test_heavy_jobs_hold_a_heavy_slot_too(self):
        os.makedirs(os.path.join(self.root, "slots"))
        big = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(64 << 20))   # a 64 GB worker: RAM never bites
        with open(os.path.join(self.root, "slots", "heavy-0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            r = self.run_runner(["true"], slots=2, heavy_slots=1, cls="heavy", wait_min=0.02, env_extra=big)
            self.assertEqual(r.rc, 73, r.err)
            self.assertEqual(self.run_runner(["true"], slots=2, heavy_slots=1, cls="normal", env_extra=big).rc, 0)
            self.assertEqual(self.run_runner(["true"], slots=2, heavy_slots=2, cls="heavy", env_extra=big).rc, 0)
        self.assertEqual(self.run_runner(["true"], heavy_slots=1, cls="heavy", env_extra=big).rc, 0)
        self.assertEqual(self.run_runner(["true"], heavy_slots="x").rc, 65)

    def meminfo(self, total_kb):
        """A fake /proc (RR_PROC, with RR_OS=linux RR_TEST=1) of a worker with total_kb of RAM, half free."""
        proc = os.path.join(self.d, "proc-%d" % total_kb)
        os.makedirs(proc, exist_ok=True)
        wfile(os.path.join(proc, "meminfo"), "MemTotal: %d kB\nMemAvailable: %d kB\n" % (total_kb, total_kb // 2))
        wfile(os.path.join(proc, "loadavg"), "0.10 0.10 0.10 1/100 1\n")
        wfile(os.path.join(proc, "cpuinfo"), "processor : 0\nprocessor : 1\n")
        return proc

    def test_heavy_slots_are_a_ceiling_the_live_ram_lowers(self):
        """2026-11-25 (hp froze at 3 heavy x 8 GB = all of its 24 GB): the runner hands out at most
        floor((total GB - 4) / 8) heavy slots, fleet heavy_slots being only the ceiling - hp's 6 gives 2 heavy
        jobs at 24 GB and 3 once it has 32 GB, with no fleet edit; a worker whose RAM holds none refuses at once."""
        os.makedirs(os.path.join(self.root, "slots"))
        hv = dict(slots=6, heavy_slots=6, cls="heavy", wait_min=0.02)
        held = []
        for i in (0, 1):
            fh = open(os.path.join(self.root, "slots", "heavy-%d" % i), "a")
            fcntl.flock(fh, fcntl.LOCK_EX)
            held.append(fh)
        self.addCleanup(lambda: [h.close() for h in held])
        linux = dict(RR_OS="linux", RR_TEST="1")
        r = self.run_runner(["true"], env_extra=dict(linux, RR_PROC=self.meminfo(24411000)), **hv)   # 24 GB: 2, both held
        self.assertEqual(r.rc, 73, r.err)
        self.assertIn("%s BUSY" % self.nonce, r.err)                         # waited for one, never refused
        self.assertEqual(self.run_runner(["true"], env_extra=dict(linux, RR_PROC=self.meminfo(32 << 20)), **hv).rc, 0)  # 32 GB: 3
        r = self.run_runner(["true"], env_extra=dict(linux, RR_PROC=self.meminfo(32 << 20)), need_gb=12, **hv)
        self.assertEqual(r.rc, 73, r.err)                                    # a 12 GB job: (32 - 4) / 12 = 2, held
        t0 = time.time()
        r = self.run_runner(["true"], env_extra=dict(linux, RR_PROC=self.meminfo(8 << 20)), **dict(hv, wait_min=5))
        self.assertEqual(r.rc, 73, r.err)                                    # 8 GB: no heavy slot at all ...
        self.assertIn("%s UNAVAIL ram-total" % self.nonce, r.err)           # ... refused, never a 5 min wait
        self.assertIn("8192 MB of RAM", r.err)
        self.assertLess(time.time() - t0, 10)
        # fleet heavy_slots 0: refused at once too, and says so
        t0 = time.time()
        r = self.run_runner(["true"], env_extra=dict(linux, RR_PROC=self.meminfo(64 << 20)), **dict(hv, heavy_slots=0, wait_min=5))
        self.assertEqual(r.rc, 73, r.err)
        self.assertIn("%s UNAVAIL heavy-slots" % self.nonce, r.err)
        self.assertIn("fleet heavy_slots is 0", r.err)
        self.assertLess(time.time() - t0, 10)
        # an unreadable total never restores the ceiling 6: the fleet mem_gb decides, else at most 1
        blind = dict(linux, RR_PROC=os.path.join(self.d, "no-proc"))
        r = self.run_runner(["true"], env_extra=blind, mem_gb=24, **hv)
        self.assertEqual(r.rc, 73, r.err)                                    # mem_gb 24: 2, both held
        self.assertIn("%s BUSY" % self.nonce, r.err)
        self.assertEqual(self.run_runner(["true"], env_extra=blind, mem_gb=32, **hv).rc, 0)       # mem_gb 32: 3
        r = self.run_runner(["true"], env_extra=blind, **hv)
        self.assertEqual(r.rc, 73, r.err)                                    # nothing known: 1 (held)
        self.assertIn("%s BUSY" % self.nonce, r.err)
        self.assertEqual(self.run_runner(["true"], mem_gb="x", **hv).rc, 65)

    def test_need_gb_is_rechecked_before_the_slot(self):
        """The client's probe can race another client: the runner re-checks free memory."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 8000000 kB\nMemAvailable: 3000000 kB\n")
        kw = dict(RR_OS="linux", RR_PROC=proc)
        r = self.run_runner(["true"], need_gb=6, wait_min=0.02, env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertEqual(self.run_runner(["true"], need_gb=2, env_extra=kw).rc, 0)

    def test_node_heap_follows_worker_ram_unless_set(self):
        """V8's ~2 GB default on an 8 GB worker OOMs `tsc -p server`: the runner sizes the heap (70% of
        RAM, 2-6 GB; 12 GB cap from 30 GB of RAM) and never overrides a caller's own --max-old-space-size."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        show = ["/bin/sh", "-c", 'printf "%s" "$NODE_OPTIONS"']
        for total_kb, want in ((8000000, "--max-old-space-size=5468"), (24000000, "--max-old-space-size=6144"),
                               (32000000, "--max-old-space-size=12288"), (65000000, "--max-old-space-size=12288"),
                               (2000000, "--max-old-space-size=2048")):
            wfile(os.path.join(proc, "meminfo"), "MemTotal: %d kB\nMemAvailable: %d kB\n" % (total_kb, total_kb // 2))
            r = self.run_runner(show, env_extra=dict(RR_OS="linux", RR_PROC=proc))
            self.assertEqual(r.out, want, r.err)
        r = self.run_runner(show, env={"NODE_OPTIONS": "--max-old-space-size=1024 --trace-warnings"},
                            env_extra=dict(RR_OS="linux", RR_PROC=proc))
        self.assertEqual(r.out, "--max-old-space-size=1024 --trace-warnings")
        r = self.run_runner(show, env={"NODE_OPTIONS": "--trace-warnings"}, env_extra=dict(RR_OS="linux", RR_PROC=proc))
        self.assertEqual(r.out, "--trace-warnings --max-old-space-size=2048")

    # ------------------------------------------------------------------------ cpu share
    def cpus(self, n):
        """A fake Linux /proc with n logical CPUs (RR_OS=linux reads it on any host)."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc, exist_ok=True)
        wfile(os.path.join(proc, "cpuinfo"), "".join("processor\t: %d\nmodel: x\n\n" % i for i in range(n)))
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\n")
        return dict(RR_OS="linux", RR_PROC=proc)

    def ran(self, argv, threads=16, files=None, env_more=None, **kw):
        """Run argv on a `threads`-CPU worker (overlay `files`, extra runner env `env_more`) -> (the argv the
        fake npx/npm got, the stdout, the runs.log line)."""
        tar = tar_of([(n, c.encode()) for n, c in (files or {}).items()])
        open(self.log, "w").close()
        r = self.run_runner(argv, tar=tar, env_extra=dict(self.cpus(threads), **(env_more or {})), **kw)
        self.assertEqual(r.rc, 0, r.err)
        tool = os.path.basename(argv[0])
        got = [c for c in self.calls() if c.startswith(tool + " ") and not re.match(r"(npm (ci|install)|npx prisma)\b", c)]
        return got[-1] if got else None, r.out, self.runs_log()[-1].split("\t")[0]   # v1 part

    def test_cpu_share_is_threads_over_effective_slots(self):
        """share = max(1, floor(threads / min(header slots, slots.cap))); one slot (share = all
        threads) leaves the command alone."""
        for threads, slots, cap, want in ((18, 8, None, 2), (18, 8, 3, 6), (8, 8, None, 1), (8, 20, None, 1),
                                          (18, 8, 0, 2), (18, 1, None, None), (18, 4, 1, None)):
            if cap is None:
                if os.path.exists(os.path.join(self.root, "slots.cap")):
                    os.unlink(os.path.join(self.root, "slots.cap"))
            else:
                wfile(os.path.join(self.root, "slots.cap"), "%d\n" % cap)
            if cap == 0:      # drained: the job never runs (covered by the slots.cap test); only the math
                continue
            cmd, _, line = self.ran(["npx", "vitest", "run"], threads=threads, slots=slots)
            self.assertEqual(cmd, "npx vitest run" + (" --maxWorkers=%d" % want if want else ""),
                             (threads, slots, cap))
            self.assertEqual(line.endswith(" [cpu_share=%s --maxWorkers]" % want), bool(want), line)

    def test_conc_max_caps_slots_and_cpu_share(self):
        """The header's conc_max (the learned ceiling) binds like slots.cap after the share level: with slots 8
        and 3 held, no 4th slot (wgate cap); cpu_share divides the threads by 3. Not a number: ignored."""
        cmd, _, _ = self.ran(["npx", "vitest", "run"], threads=18, slots=8, conc_max=3)
        self.assertEqual(cmd, "npx vitest run --maxWorkers=6")
        cmd, _, _ = self.ran(["npx", "vitest", "run"], threads=18, slots=8, conc_max="x")
        self.assertEqual(cmd, "npx vitest run --maxWorkers=2")
        slots = os.path.join(self.root, "slots")
        os.makedirs(slots, exist_ok=True)
        held = [open(os.path.join(slots, str(i)), "a") for i in range(3)]
        self.addCleanup(lambda: [h.close() for h in held])
        for h in held:
            fcntl.flock(h, fcntl.LOCK_EX)
        self.assertEqual(self.run_runner(["true"], slots=8, conc_max=3, wait_min=0.02).rc, 73)
        self.assertEqual(wgate_of(self.runs_log()[-1]), "cap")
        self.assertEqual(self.run_runner(["true"], slots=8, conc_max=4).rc, 0)

    def test_cpu_share_takes_the_threads_free_when_the_job_starts(self):
        """trialvm (20 threads, 14 slots): the floor share is 1, but a lone job on an idle worker gets the free
        threads (20 - load 1.2). Running peers' recorded shares and the load both count; peers still preparing
        split the free threads with us; never under the floor, never over the share level's cores."""
        slots_dir = os.path.join(self.root, "slots")
        loadavg = os.path.join(self.d, "proc", "loadavg")

        def share(load, held=(), level=None, planning=False):
            os.makedirs(os.path.dirname(loadavg), exist_ok=True)
            wfile(loadavg, "%s 1.00 1.00 2/800 123\n" % load)
            os.makedirs(slots_dir, exist_ok=True)
            hs = []
            if planning:                                 # another job is sizing itself right now
                h = open(os.path.join(slots_dir, ".cpu_lock"), "a")
                fcntl.flock(h, fcntl.LOCK_EX)
                hs.append(h)
            for i, rec in held:
                h = open(os.path.join(slots_dir, str(i)), "a")
                fcntl.flock(h, fcntl.LOCK_EX)
                hs.append(h)
                if rec is not None:
                    wfile(os.path.join(slots_dir, "%d.cpu" % i), "%s\n" % rec)
            try:
                cmd, _, line = self.ran(["npx", "vitest", "run"], threads=20, slots=14,
                                        env_more={"RR_SHARE_FILE": self.share(level)["RR_SHARE_FILE"]})
            finally:
                for h in hs:
                    h.close()
            m = re.search(r"--maxWorkers=(\d+)$", cmd)
            self.assertEqual(bool(m), "[cpu_share=" in line, line)
            return int(m.group(1)) if m else None

        self.assertEqual(share("1.20"), 18)                        # idle: the free threads, not 20 / 14 = 1
        self.assertEqual(share("19.50"), 1)                        # busy machine: the floor share
        self.assertEqual(share("0.00", held=[(0, 10), (1, None)]), 5)   # (20 - 10) split with the peer preparing
        self.assertEqual(share("0.00", held=[(0, 12), (1, 12)]), 1)     # the threads are promised: the floor
        self.assertEqual(share("0.00", held=[(0, "x")]), 10)       # a garbled record = a peer preparing
        self.assertEqual(share("0.00", level="cpu=50"), 10)        # never past the share level's cores
        self.assertEqual(share("1.20", planning=True), 1)          # a peer still planning (2 s at most): the floor
        # all 20 free: the tool's own default already uses them (no flag); a freed slot's old record is no peer
        wfile(os.path.join(slots_dir, "5.cpu"), "20\n")
        self.assertIsNone(share("0.00"))
        # what the job was given is on record for the next one; a command we do not size records the floor
        with open(os.path.join(slots_dir, "0.cpu")) as f:
            self.assertEqual(f.read(), "20\n")
        self.ran(["npx", "tsc", "--noEmit"], threads=20, slots=14)
        with open(os.path.join(slots_dir, "0.cpu")) as f:
            self.assertEqual(f.read(), "1\n")


    def test_a_mac_job_takes_half_the_idle_cores_its_peers_were_promised(self):
        slots_dir = os.path.join(self.root, "slots")
        os.makedirs(slots_dir, exist_ok=True)
        h = open(os.path.join(slots_dir, "0"), "a")
        self.addCleanup(h.close)
        fcntl.flock(h, fcntl.LOCK_EX)
        wfile(os.path.join(slots_dir, "0.cpu"), "18\n")

        def workers(idle):
            sample = " us sy id   1m   5m   15m\n %d  0 %d  27.0 26.0 23.0\n" % (100 - idle, idle)
            cmd, _, _ = self.ran(["npx", "vitest", "run"], slots=9, env_more=dict(
                self.share("high", self.NICK), RR_OS="darwin", RR_SYSCTL_vm_loadavg="{ 27.0 26.0 23.0 }",
                RR_SYSCTL_cpu_sample=sample, RR_SYSCTL_kern_memorystatus_level="80",
                RR_SYSCTL_kern_memorystatus_vm_pressure_level="1"))
            return int(re.search(r"--maxWorkers=(\d+)$", cmd).group(1))
        self.assertEqual(workers(50), 4)     # 9 idle cores
        self.assertEqual(workers(0), 2)      # none idle: the floor, 18 / 9

    def test_vitest_gets_max_workers_after_run_unless_the_caller_chose(self):
        cmd, _, line = self.ran(["npx", "vitest", "run", "src", "--bail", "--", "x"], slots=8)
        self.assertEqual(cmd, "npx vitest run --maxWorkers=2 src --bail -- x")
        self.assertIn(" argv=npx vitest run src --bail -- x [cpu_share=2 --maxWorkers]", line)  # requested argv
        for own in (["--maxWorkers=4"], ["--max-workers", "4"], ["--minWorkers=1"],
                    ["--poolOptions.threads.maxThreads=2"], ["--no-file-parallelism"],
                    ["--fileParallelism=false"], ["--pool=forks"], ["--pool", "threads"],
                    ["--inspect-brk"], ["--browser.enabled"]):
            cmd, _, line = self.ran(["npx", "vitest", "run"] + own, slots=8)
            self.assertEqual(cmd, " ".join(["npx", "vitest", "run"] + own), own)
            self.assertNotIn("cpu_share", line)
        cmd, _, _ = self.ran(["npx", "vitest", "run"], slots=8, env={"VITEST_MAX_WORKERS": "3"})
        self.assertEqual(cmd, "npx vitest run")
        cmd, _, _ = self.ran(["npx", "vitest"], slots=8)              # not `vitest run`: untouched
        self.assertEqual(cmd, "npx vitest")
        cmd, _, _ = self.ran(["npx", "--", "vitest", "run"], slots=8)  # after a `--`: not ours to edit
        self.assertEqual(cmd, "npx -- vitest run")

    def test_a_config_limit_wins_over_the_cap(self):
        """The CLI value would override a deliberate config limit (sequential DB tests), so a config
        that names one - in the cwd, or via --config / --root - means no cap."""
        seq = "export default { test: { fileParallelism: false } }\n"
        for files, extra in (({"vitest.config.ts": seq}, []), ({"vite.config.mts": "test:{maxWorkers:1}"}, []),
                             ({"vitest.workspace.ts": "export default ['a']"}, []),
                             ({"cfg/x.ts": "poolOptions:{threads:{singleThread:true}}"}, ["--config", "cfg/x.ts"]),
                             ({"cfg/x.ts": "maxWorkers: 1"}, ["-c=cfg/x.ts"]),
                             ({"sub/vitest.config.js": seq}, ["--root", "sub"])):
            cmd, _, _ = self.ran(["npx", "vitest", "run"] + extra, slots=8, files=files)
            self.assertEqual(cmd, " ".join(["npx", "vitest", "run"] + extra), files)
        cmd, _, _ = self.ran(["npx", "vitest", "run"], slots=8,
                             files={"vitest.config.ts": "export default { test: { environment: 'node' } }"})
        self.assertEqual(cmd, "npx vitest run --maxWorkers=2")       # a config with no limit: capped

    def test_jest_gets_max_workers_unless_set(self):
        cmd, _, line = self.ran(["npx", "jest", "--ci"], slots=8)
        self.assertEqual(cmd, "npx jest --maxWorkers=2 --ci")
        self.assertTrue(line.endswith(" [cpu_share=2 --maxWorkers]"), line)
        for own in (["-i"], ["--runInBand"], ["-w", "4"], ["-w4"], ["--maxWorkers=50%"], ["--max-workers=3"]):
            cmd, _, _ = self.ran(["npx", "jest"] + own, slots=8)
            self.assertEqual(cmd, " ".join(["npx", "jest"] + own), own)
        cmd, _, _ = self.ran(["npx", "jest"], slots=8, files={"jest.config.js": "module.exports={maxWorkers:1}"})
        self.assertEqual(cmd, "npx jest")
        pj = json.dumps({"dependencies": {"@prisma/client": "5"}, "jest": {"maxWorkers": 2}})
        cmd, _, _ = self.ran(["npx", "jest"], slots=8, files={"package.json": pj})
        self.assertEqual(cmd, "npx jest")

    def test_npm_script_running_plain_vitest_gets_the_env_knobs(self):
        """argv injection cannot reach inside `npm test`: a script that is one plain vitest command
        gets VITEST_MAX_WORKERS (vitest 4+) and VITEST_MAX_THREADS / _FORKS (vitest 3) instead."""
        scripts = {"test": "vitest run", "test:int": 'A=1 DB="postgresql://x?y=5" vitest run src/it/',
                   "test:seq": "vitest run --no-file-parallelism", "test:chain": "vitest run && echo ok",
                   "test:jest": "jest", "lint": "eslint ."}
        pj = json.dumps({"dependencies": {"@prisma/client": "5"}, "scripts": scripts})
        for argv, want in ((["npm", "test"], "2/2/2"), (["npm", "-s", "run", "test:int"], "2/2/2"),
                           (["npm", "run", "test:seq"], "//"), (["npm", "run", "test:chain"], "//"),
                           (["npm", "run", "test:jest"], "//"), (["npm", "run", "lint"], "//"),
                           (["npm", "test", "--", "--maxWorkers=1"], "//"),
                           (["npm", "--prefix", "x", "test"], "//")):
            cmd, out, line = self.ran(argv, slots=8, files={"package.json": pj})
            self.assertEqual(cmd, " ".join(argv))                    # the argv itself never changes
            self.assertIn("cpu-env=%s\n" % want, out, argv)
            self.assertEqual(line.endswith(" [cpu_share=2 env]"), want != "//", line)
        _, out, _ = self.ran(["npm", "test"], slots=8,
                             files={"package.json": pj, "vitest.config.ts": "fileParallelism: false"})
        self.assertIn("cpu-env=//\n", out)

    def test_non_test_commands_are_untouched(self):
        for argv in (["npx", "tsc", "--noEmit"], ["npx", "eslint", "."], ["npm", "run", "build"]):
            cmd, out, line = self.ran(argv, slots=8)
            self.assertEqual(cmd, " ".join(argv))
            self.assertNotIn("cpu_share", line)
        r = self.run_runner(["/bin/sh", "-c", 'printf "%s" "${VITEST_MAX_WORKERS-unset}"'],
                            slots=8, env_extra=self.cpus(16))
        self.assertEqual(r.out, "unset")

    def test_each_shard_gets_the_same_per_job_cap(self):
        """A sharded run sends vitest run --shard=i/n to each worker (rd_run.shard_argv): every shard
        is capped by its own worker's share, after `run` like the shard flag."""
        import rd_run
        for i in (1, 2, 3):
            sargv = rd_run.shard_argv(["npx", "vitest", "run", "src"], i, 3)
            cmd, _, _ = self.ran(sargv, slots=8)
            self.assertEqual(cmd, "npx vitest run --maxWorkers=2 --shard=%d/3 src" % i)

    def test_declared_outputs_are_removed_from_the_mirror_first(self):
        wfile(os.path.join(self.src, ".gitignore"), "node_modules\n.env*\ndist\n")
        self.git("-C", self.src, "commit", "-qam", "ignore dist")
        sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"), "HEAD:refs/heads/x")
        r = self.run_runner(["/bin/sh", "-c", "mkdir -p dist/a && touch dist/a/old"], sha=sha)
        self.assertEqual(r.rc, 0, r.err)
        r = self.run_runner(["/bin/sh", "-c", "test -e dist/a/old"], sha=sha)
        self.assertEqual(r.rc, 0, r.err)                      # ignored: git clean keeps it
        r = self.run_runner(["/bin/sh", "-c", "test ! -e dist"], sha=sha, outputs=["dist"])
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(self.run_runner(["true"], outputs=["../x"]).rc, 65)

    def test_deps_stamp_digest_matches_the_pool_probe(self):
        """rd_pool.deps_shas() must equal the sha the runner puts first in .rr-deps-stamp, or the
        probe never sees a worker as warm."""
        import rd_pool
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        with open(os.path.join(self.mirror, "node_modules", ".rr-deps-stamp")) as f:
            stamp = f.read()
        self.assertEqual(stamp.split(" ")[0], rd_pool.deps_shas(self.src, [""])[0][1])

    def test_linux_store_clone_uses_reflink_cp(self):
        """RR_OS=linux -> `cp -a --reflink=auto`: reused on a real Linux host; on BSD cp the flag is
        rejected, which must fall back quietly to npm ci (the mac path is untouched)."""
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        r = self.run_runner(["true"], wt12="fedcba987654", env_extra={"RR_OS": "linux"})
        self.assertEqual(r.rc, 0, r.err)
        if sys.platform.startswith("linux"):
            self.assertIn("reused from the mini's shared store (no npm ci)", r.err)
        else:
            self.assertNotIn("shared store", r.err)

    # ------------------------------------------------------------------------ containers
    def test_containers_removed_on_success_kept_on_failure(self):
        wfile(os.path.join(self.d, "ps.out"), "%s\n" % PG1)
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        ps = [c for c in self.calls() if c.startswith("docker ps -a --no-trunc --filter label=rdocker.rrun=")]
        self.assertRegex(ps[0], r"^docker ps -a --no-trunc --filter label=rdocker\.rrun=[0-9a-f]{32} "
                                r"--format \{\{\.ID\}\}\t\{\{\.Label \"rdocker\.keep\"\}\}$")
        self.assertNotIn(self.nonce, ps[0])                         # label token != status nonce
        self.assertIn("docker rm -f -v " + PG1, self.calls())
        os.remove(self.log)
        r = self.run_runner(["/bin/sh", "-c", "exit 7"])
        self.assertEqual(r.rc, 7)
        self.assertFalse([c for c in self.calls() if c.startswith("docker rm")])
        self.assertIn("%s KEPT %s" % (self.nonce, PG1[:12]), r.err)

    def test_docker_shim_labels_and_passes_through(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(5)
        port = srv.getsockname()[1]
        wfile(os.path.join(self.d, "port.out"), "5432/tcp -> 0.0.0.0:%d\n" % port)
        script = ("docker run img a; docker --context x run -d img; docker container create img; "
                  "docker ps -a; docker exec c ls '-l a'; command -v docker")
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", script])
        srv.close()
        self.assertEqual(r.rc, 0, r.err)
        self.assertLess(time.time() - t0, 10)
        calls = [c for c in self.calls() if c.startswith("docker ") and " --filter label=rdocker.rrun=" not in c]
        lab = "--label " + calls[0].split()[3]
        self.assertRegex(lab, r"^--label rdocker\.rrun=[0-9a-f]{32}$")
        self.assertNotIn(self.nonce, lab)
        self.assertEqual(calls, ["docker run %s img a" % lab, "docker --context x run %s -d img" % lab,
                                 "docker --context x port cid123", "docker container create %s img" % lab,
                                 "docker ps -a", "docker exec c ls -l a"])
        self.assertIn("cid123", r.out)
        shim = r.out.strip().splitlines()[-1]
        self.assertTrue(shim.startswith(os.path.join(self.root, "tmp")), shim)
        self.assertFalse(os.path.exists(shim))                     # per-run dir removed


    # ---------------------------------------------------------------- exactly-once handshake
    def test_no_go_eof_means_no_spawn_and_cleanup(self):
        marker = os.path.join(self.d, "ran")
        tar = tar_of([(".env", b"SECRET=1\n")])

        def act(p):
            end = time.time() + 20
            while (self.nonce + " READY").encode() not in b"".join(self.err_so_far):
                self.assertLess(time.time(), end)
                time.sleep(0.05)
            self.assertTrue(os.path.exists(os.path.join(self.mirror, ".env")))
            time.sleep(0.3)
            p.stdin.close()                                  # laptop gone after READY, before GO
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], tar=tar, action=act, go=False)
        self.assertEqual(r.rc, 130, r.err)
        self.assertFalse(os.path.exists(marker))             # never spawned
        self.assertIn(self.nonce + " READY", r.err)
        self.assertNotIn(self.nonce + " STARTED", r.err)
        self.assertIn("command was not started", r.err)
        self.assertFalse(os.path.exists(os.path.join(self.mirror, ".env")))   # env file deleted
        self.assertFalse(os.path.exists(os.path.join(self.root, "slots", "0.who")))
        self.assertEqual(os.listdir(os.path.join(self.root, "tmp")), [])     # shim dir removed
        with open(os.path.join(self.root, "slots", "0")) as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)  # slot released

    def test_int_before_go_or_heartbeats_only_never_spawn(self):
        marker = os.path.join(self.d, "ran")

        def int_first(p):
            p.stdin.write(b"..INT\n")
            p.stdin.flush()
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], action=int_first, go=False)
        self.assertEqual(r.rc, 130, r.err)
        self.assertFalse(os.path.exists(marker))
        # heartbeats alone keep it waiting; the heartbeat timeout then gives up without spawning
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], go=False, hb_timeout=1, timeout=20)
        self.assertEqual(r.rc, 130, r.err)
        self.assertFalse(os.path.exists(marker))
        # GO between heartbeat dots is recognised
        def dotted_go(p):
            self.wait_for(os.path.join(self.root, "slots", "0.who"))
            p.stdin.write(b"...GO\n.")
            p.stdin.flush()
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], action=dotted_go, go=False)
        self.assertEqual(r.rc, 0, r.err)
        self.assertTrue(os.path.exists(marker))

    def test_nonce_invisible_to_the_command(self):
        r = self.run_runner(["/bin/sh", "-c", "env; cat \"$(command -v docker)\""])
        self.assertEqual(r.rc, 0, r.err)
        self.assertNotIn(self.nonce, r.out)
        self.assertRegex(r.out, r"\$LABEL = 'rdocker\.rrun=[0-9a-f]{32}'")

    # ------------------------------------------------------------------ local file: deps
    def commit(self, files):
        """Commit `files` in the source repo and push them to the bare repo (the laptop's push)."""
        for n, c in files.items():
            os.makedirs(os.path.dirname(os.path.join(self.src, n)) or self.src, exist_ok=True)
            wfile(os.path.join(self.src, n), c)
        self.git("-C", self.src, "add", "-A")
        self.git("-C", self.src, "commit", "-qm", "more")
        self.sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"),
                 "HEAD:refs/rrun/" + WT)

    LOCAL_KW = {"relcwd": "server", "stamps": {"dirs": ["server"]}}
    BUILD = ("test ! -e ../packages/core/src/BROKEN && mkdir -p ../packages/core/dist"
             " && cp ../packages/core/src/index.js ../packages/core/dist/index.js")

    def local_dep_repo(self):
        """dentall layout (2026-11-06): server depends on `file:../packages/core`, whose build output
        packages/core/dist is gitignored and only (re)built by server's postinstall."""
        self.commit({".gitignore": "node_modules\n.env*\ndist/\n",
                     "packages/core/package.json": json.dumps({"name": "core", "main": "dist/index.js"}),
                     "packages/core/src/index.js": "v1",
                     "server/package.json": json.dumps({"dependencies": {"core": "file:../packages/core"},
                                                        "scripts": {"postinstall": self.BUILD}}),
                     "server/package-lock.json": "{}"})

    def test_local_file_dep_rebuilt_when_its_source_changes_without_a_lockfile_change(self):
        """Negative control for the stale-dist defect: the dep's SOURCE changes (here a dirty tracked
        file in the overlay), the lockfile does not. Before the fix npm ci was skipped and the
        command read the old dist/ ("v1")."""
        self.local_dep_repo()
        env = {"FAKE_RUN_SCRIPTS": "1"}
        post = lambda: [c for c in self.calls() if c == "npm run postinstall"]           # noqa: E731
        ci = lambda: [c for c in self.calls() if c.startswith("npm ci")]                  # noqa: E731
        cat = ["cat", "../packages/core/dist/index.js"]
        r = self.run_runner(cat, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out), (0, "v1"), r.err)
        self.assertEqual((len(ci()), len(post())), (1, 1))      # npm ci ran postinstall itself
        r = self.run_runner(cat, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out), (0, "v1"), r.err)
        self.assertEqual((len(ci()), len(post())), (1, 1))      # warm: nothing reruns
        v2 = tar_of([("packages/core/src/index.js", b"v2")])
        r = self.run_runner(cat, tar=v2, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out), (0, "v2"), r.err)       # rebuilt, not the stale v1
        self.assertIn("local package source changed or unbuilt", r.err)
        self.assertEqual((len(ci()), len(post())), (1, 2))      # no npm ci; server's postinstall
        r = self.run_runner(cat, tar=v2, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out, len(post())), (0, "v2", 2), r.err)   # warm again
        r = self.run_runner(cat, env=env, **self.LOCAL_KW)     # the edit reverted on the laptop
        self.assertEqual((r.rc, r.out), (0, "v1"), r.err)
        # a new untracked source file is source too
        r = self.run_runner(cat, tar=tar_of([("packages/core/src/extra.js", b"x")]), env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, len(post())), (0, 4), r.err)

    def test_local_file_dep_rebuild_failure_is_78_and_never_runs_stale(self):
        self.local_dep_repo()
        env = {"FAKE_RUN_SCRIPTS": "1"}
        marker = os.path.join(self.d, "ran")
        cmd = ["/bin/sh", "-c", "touch %s; cat ../packages/core/dist/index.js" % marker]
        self.assertEqual(self.run_runner(cmd, env=env, **self.LOCAL_KW).rc, 0)
        os.unlink(marker)
        broken = tar_of([("packages/core/src/index.js", b"v2"), ("packages/core/src/BROKEN", b"")])
        r = self.run_runner(cmd, tar=broken, env=env, **self.LOCAL_KW)
        self.assertEqual(r.rc, 78, r.err)
        self.assertIn("npm run postinstall failed in ./server on the Mac mini", r.err)
        self.assertFalse(os.path.exists(marker))
        r = self.run_runner(cmd, tar=broken, env=env, **self.LOCAL_KW)   # no stamp was written
        self.assertEqual(r.rc, 78, r.err)
        r = self.run_runner(cmd, tar=tar_of([("packages/core/src/index.js", b"v2")]), env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out), (0, "v2"), r.err)

    def test_local_dep_lifecycle_scripts_and_link_spec(self):
        """npm ci runs a linked package's own preinstall/install/postinstall/prepare, so a rebuild
        does too (dependencies first, then the depending package). `link:` counts; a dep outside
        the mirror, a registry dep and a tarball do not."""
        self.commit({".gitignore": "node_modules\n.env*\ndist/\n",
                     "packages/a/package.json": json.dumps({"name": "a", "scripts": {"prepare": "true"},
                                                            "dependencies": {"b": "file:../b"}}),
                     "packages/a/src.js": "1",
                     "packages/b/package.json": json.dumps({"name": "b", "scripts": {"install": "true"}}),
                     "packages/b/src.js": "1",
                     "server/package.json": json.dumps({"dependencies": {
                         "a": "link:../packages/a", "x": "^1.0.0", "t": "file:../t.tgz",
                         "o": "file:../../outside"}}),
                     "server/package-lock.json": "{}"})
        self.assertEqual(self.run_runner(["true"], **self.LOCAL_KW).rc, 0)
        n = len(self.calls())
        r = self.run_runner(["true"], tar=tar_of([("packages/b/src.js", b"2")]), **self.LOCAL_KW)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual([c for c in self.calls()[n:] if c.startswith(("npm", "npx"))],
                         ["npm run install", "npm run prepare"])   # b, then a

    def test_local_dep_without_build_scripts_runs_nothing(self):
        """admin-core layout: a source-only file: dep and no lifecycle scripts anywhere."""
        self.commit({"packages/c/package.json": json.dumps({"name": "c", "main": "src/index.ts"}),
                     "packages/c/src/index.ts": "1",
                     "server/package.json": json.dumps({"dependencies": {"c": "file:../packages/c"}}),
                     "server/package-lock.json": "{}"})
        self.assertEqual(self.run_runner(["true"], **self.LOCAL_KW).rc, 0)
        n = len(self.calls())
        r = self.run_runner(["true"], tar=tar_of([("packages/c/src/index.ts", b"2")]), **self.LOCAL_KW)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual([c for c in self.calls()[n:] if c.startswith(("npm", "npx"))], [])

    @unittest.skipUnless(sys.platform == "darwin", "APFS cp -c is macOS only")
    def test_store_clone_into_a_new_mirror_still_builds_local_deps(self):
        """The shared store holds node_modules only; a new mirror's ignored dist/ does not exist yet,
        so a store hit must still run the build (the clone never carries a local-build stamp)."""
        self.local_dep_repo()
        env = {"FAKE_RUN_SCRIPTS": "1"}
        cat = ["cat", "../packages/core/dist/index.js"]
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).out, "v1")
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"),
                 "HEAD:refs/rrun/fedcba987654")
        r = self.run_runner(cat, env=env, wt12="fedcba987654", **self.LOCAL_KW)
        self.assertIn("reused from the mini's shared store", r.err)
        self.assertEqual((r.rc, r.out), (0, "v1"), r.err)

    def test_local_dep_entry_missing_rebuilds_once_and_settles(self):
        """A declared entry that vanished (its dist/ deleted, never built in this mirror) rebuilds even
        with unchanged source; an entry the build never makes is remembered, not rebuilt every run."""
        self.local_dep_repo()
        env = {"FAKE_RUN_SCRIPTS": "1"}
        post = lambda: len([c for c in self.calls() if c == "npm run postinstall"])      # noqa: E731
        cat = ["cat", "../packages/core/dist/index.js"]
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).out, "v1")
        os.unlink(os.path.join(self.mirror, "packages/core/dist/index.js"))
        r = self.run_runner(cat, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out, post()), (0, "v1", 2), r.err)     # entry gone -> rebuilt
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).rc, 0)
        self.assertEqual(post(), 2)                                     # unchanged: nothing reruns
        # an entry the build never produces (types here): stamped once, then settled
        self.commit({"packages/core/package.json": json.dumps(
            {"name": "core", "main": "dist/index.js", "exports": {".": {"types": "./dist/index.d.ts",
                                                                      "default": "./dist/index.js"},
                                                                "./*": "./dist/*.js"}})})
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).rc, 0)
        n = post()
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).rc, 0)
        self.assertEqual(post(), n)

    def test_workspace_symlink_dep_found_without_a_file_spec(self):
        """npm workspaces link members into node_modules with no `file:` spec in package.json; a
        symlink resolving inside the mirror is a local package too (one outside it is not)."""
        self.commit({".gitignore": "node_modules\n.env*\ndist/\n",
                     "packages/core/package.json": json.dumps({"name": "@s/core", "main": "dist/index.js"}),
                     "packages/core/src/index.js": "v1",
                     "server/package.json": json.dumps({"dependencies": {"@s/core": "*"},
                                                        "scripts": {"postinstall": self.BUILD}}),
                     "server/package-lock.json": "{}"})
        env = {"FAKE_RUN_SCRIPTS": "1"}
        post = lambda: len([c for c in self.calls() if c == "npm run postinstall"])      # noqa: E731
        cat = ["cat", "../packages/core/dist/index.js"]
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).out, "v1")
        scope = os.path.join(self.mirror, "server", "node_modules", "@s")
        os.makedirs(scope)
        os.symlink("../../../packages/core", os.path.join(scope, "core"))     # what npm would link
        os.symlink(self.d, os.path.join(self.mirror, "server", "node_modules", "outside"))
        r = self.run_runner(cat, env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, post()), (0, 2), r.err)                 # first sight: built + stamped
        self.assertIn("(./packages/core)", r.err)
        self.assertEqual(self.run_runner(cat, env=env, **self.LOCAL_KW).rc, 0)
        self.assertEqual(post(), 2)
        r = self.run_runner(cat, tar=tar_of([("packages/core/src/index.js", b"v2")]), env=env, **self.LOCAL_KW)
        self.assertEqual((r.rc, r.out, post()), (0, "v2", 3), r.err)

    def test_postinstall_without_prisma_or_local_deps_runs_nothing(self):
        pkg = json.dumps({"scripts": {"postinstall": "node build.js"}}).encode()
        tar = tar_of([("server/package.json", pkg), ("server/package-lock.json", b"{}")])
        for _ in range(2):
            self.assertEqual(self.run_runner(["true"], tar=tar, **self.LOCAL_KW).rc, 0)
        self.assertEqual([c for c in self.calls() if c.startswith(("npm run", "npx"))], [])
        self.assertFalse(os.path.exists(os.path.join(self.mirror, "server", "node_modules", ".rr-local-stamp")))

    def test_deps_failure_is_78_and_command_not_started(self):
        marker = os.path.join(self.d, "ran")
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], env={"FAKE_NPM_FAIL": "1"})
        self.assertEqual(r.rc, 78, r.err)
        self.assertIn("npm ci --no-audit --no-fund failed in ./ on the Mac mini (exit 3)", r.err)
        self.assertIn("npm ERR! boom", r.err)
        self.assertNotIn(self.nonce + " READY", r.err)
        self.assertFalse(os.path.exists(marker))

    # ------------------------------------------------------------------------ run log
    def runs_log(self):
        with open(os.path.join(self.root, "log", "runs.log")) as f:
            return f.read().splitlines()

    def test_runs_log_measures_the_commands_cpu(self):
        """2026-11-25 runs.log tail `cpu_s=`: the command's reaped CPU (times() around its own supervise: the
        prepare's 1.5 s npm ci is not in it); one that never ran has none."""
        r = self.run_runner(["/usr/bin/perl", "-e", DEMAND], env={"FAKE_BURN_CPU": "1"})
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("npm ci --no-audit --no-fund", " ".join(self.calls()))      # the prepare burned its 1.5 s
        m = re.search(r" spred_s=\S+ cpu_s=([\d.]+) away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$", self.runs_log()[-1])
        self.assertTrue(m, self.runs_log()[-1])
        self.assertGreaterEqual(float(m.group(1)), 0.5)
        self.assertLess(float(m.group(1)), 2.2)                                     # prepare excluded
        os.makedirs(os.path.join(self.root, "slots"), exist_ok=True)
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.run_runner(["true"], wait_min=0.01).rc, 73)
        self.assertRegex(self.runs_log()[-1], r"outcome=busy .* cpu_s=- away_s=- peak_mb=- wgate=\S+ placed=\S+ guess=\S+$")

    def test_runs_log_peak_mb_of_the_command_only(self):
        """runs.log peak_mb: the command's largest process (getrusage children maxrss, checked against
        times()); `-` when the prepare peaked higher (its npm children are already in the max), when the
        decoded struct disagrees with times() (a wrong syscall number or layout), and after Docker."""
        r = self.run_runner(["/usr/bin/perl", "-e", HOLD200])
        self.assertEqual(r.rc, 0, r.err)
        self.assertGreaterEqual(int(peak_of(self.runs_log()[-1])), 150, self.runs_log()[-1])
        r = self.run_runner(["true"], env={"FAKE_ALLOC_MB": "300"})
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("npm ci --no-audit --no-fund", " ".join(self.calls()))
        self.assertEqual(peak_of(self.runs_log()[-1]), "-")
        r = self.run_runner(["/usr/bin/perl", "-e", HOLD200], env_extra=dict(RR_TEST="1", RR_RUSAGE_NR=SYNC_NR))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(peak_of(self.runs_log()[-1]), "-")
        r = self.run_runner(["/bin/sh", "-c", "docker ps >/dev/null; exec /usr/bin/perl -e \"$HOLD\""],
                            env={"HOLD": HOLD200})
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("%s DOCKER" % self.nonce, r.err)
        self.assertEqual(peak_of(self.runs_log()[-1]), "-")

    def test_runs_log_wgate_names_what_the_slot_wait_waited_on(self):
        """runs.log wgate: the last reason the slot wait waited - full / spare / gap / heavy / mem / cap, `-`
        with no wait."""
        kw = self.spare_env()
        slots = os.path.join(self.root, "slots")
        self.assertEqual(self.run_runner(["true"], env_extra=kw).rc, 0)
        self.assertEqual(wgate_of(self.runs_log()[-1]), "-")
        with open(os.path.join(slots, "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            run = lambda **h: self.run_runner(["true"], wait_min=0.02, env_extra=kw, **h)  # noqa: E731
            self.assertEqual(run(slots=1).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "full")
            self.spare_stamp(1, 5)                                     # inside the growth gap, no refill left
            self.assertEqual(run(slots=3, slots_base=1).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "gap")
            busy = dict(kw, RR_PROC=self.meminfo(16 << 20))
            wfile(os.path.join(busy["RR_PROC"], "loadavg"), "9.0 9.0 9.0 1/100 1\n")   # no spare room
            self.assertEqual(self.run_runner(["true"], wait_min=0.02, slots=3, slots_base=1, env_extra=busy).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "spare")
            self.assertEqual(run(slots=3, conc_max=1).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "cap")
            self.assertEqual(run(slots=3, need_gb=60).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "mem")
        with open(os.path.join(slots, "heavy-0"), "a") as hk:
            fcntl.flock(hk, fcntl.LOCK_EX)
            big = dict(RR_OS="linux", RR_TEST="1", RR_PROC=self.meminfo(64 << 20))
            self.assertEqual(self.run_runner(["true"], wait_min=0.02, slots=2, heavy_slots=1, cls="heavy",
                                             env_extra=big).rc, 73)
            self.assertEqual(wgate_of(self.runs_log()[-1]), "heavy")

    # ---- fit-shadow.jsonl: what admission by measured use would have said (fit_shadow), acted on by nothing
    KEY = SLUG + " true"

    def fit_file(self, **kw):
        """state/fit.json as rd-fitlog.py writes it: 8 cores, one in use, this test's command 1000 MB on one core."""
        os.makedirs(os.path.join(self.root, "state"), exist_ok=True)
        path = os.path.join(self.root, "state", "fit.json")
        wfile(path, json.dumps(dict({"t": int(time.time()), "cores": 8, "busy": 1, "free_mb": 9000, "jobs": {},
                                     "sizes": {self.KEY: [1000, 1]}, "typical": [2000, 2]}, **kw)))
        return path

    def fit_env(self, avail_mb=12000, io=0):
        kw = self.spare_env()
        wfile(os.path.join(kw["RR_PROC"], "meminfo"), "MemTotal: 16000000 kB\nMemAvailable: %d kB\n" % (avail_mb * 1024))
        os.makedirs(os.path.join(kw["RR_PROC"], "pressure"), exist_ok=True)
        wfile(os.path.join(kw["RR_PROC"], "pressure", "io"), "some avg10=%.2f avg60=0.00 avg300=0.00 total=1\n" % io)
        return kw

    def held_by(self, slot, label, cmd):
        """A slot another run holds, with the files its runner wrote."""
        self.holding(str(slot))
        base = os.path.join(self.root, "slots", str(slot))
        wfile(base + ".who", "%s 1700 %d %s\n" % (SLUG, os.getpid(), WT))
        wfile(base + ".own", "id=x\tstart=1700\tpid=%d\tlabel=%s\tcmd=%s\n" % (os.getpid(), label, cmd))

    def shadow(self):
        path = os.path.join(self.root, "log", "fit-shadow.jsonl")
        with open(path) as f:
            events = [json.loads(line) for line in f]
        os.unlink(path)
        return events

    def test_fit_shadow_records_an_admission(self):
        self.fit_file()
        self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)
        (e,) = self.shadow()
        self.assertRegex(e.pop("run"), r"^[0-9a-f]+$")
        self.assertAlmostEqual(e.pop("t"), time.time(), delta=20)
        self.assertEqual(e, {"event": "admitted", "wgate": "-", "fit": [], "known": True, "mb": 1000, "cores": 1})

    def test_fit_shadow_knows_a_command_by_the_name_the_watcher_gives_it(self):
        seen = []

        def watch(_):
            self.wait_for(started)
            seen.extend(rd_fitlog.held_jobs(self.root))
            wfile(release, "")
        started, release = os.path.join(self.d, "started"), os.path.join(self.d, "release")
        script = os.path.join(self.d, "s.sh")
        wfile(script, "touch '%s'; until [ -e '%s' ]; do sleep 0.1; done\n" % (started, release))
        argv = ["/bin/sh", script, "--shard"]
        self.assertEqual(self.run_runner(argv + ["1/2"], action=watch, env_extra=self.fit_env()).rc, 0)
        self.assertRegex(seen[0]["cmd"], r" --shard 1/2$")
        self.fit_file(sizes={rd_fitlog.command_key(seen[0]["repo"], seen[0]["cmd"]): [700, 1]})
        self.shadow()
        self.assertEqual(self.run_runner(argv + ["2/2"], env_extra=self.fit_env()).rc, 0)
        self.assertEqual((self.shadow()[0]["known"], len(seen)), (True, 1))

    def test_fit_shadow_reads_memory_and_disk_live_on_linux(self):
        self.fit_file()
        self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env(avail_mb=5000, io=60)).rc, 0)
        self.assertEqual(self.shadow()[0]["fit"], ["memory", "disk"])

    def test_fit_shadow_takes_the_smaller_of_live_and_sampled_memory(self):
        """Live memory freed since the sample is not room: what each job uses now is as old as the sample."""
        for free, jobs, want in ((5000, {}, ["memory"]), (5000, {"gone": [500, 0]}, [])):
            self.fit_file(free_mb=free, jobs=jobs)
            self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)
            self.assertEqual(self.shadow()[0]["fit"], want)

    def test_fit_shadow_on_a_mac_uses_the_sampled_memory(self):
        for free, jobs, want in ((9000, {}, []), (5000, {}, ["memory"]), (5000, {"gone": [500, 0]}, [])):
            self.fit_file(free_mb=free, jobs=jobs)
            self.assertEqual(self.run_runner(["true"], env_extra=dict(RR_OS="darwin")).rc, 0)
            self.assertEqual(self.shadow()[0]["fit"], want)

    def test_fit_shadow_unknown_command_is_the_larger_of_its_need_and_the_typical_size(self):
        self.fit_file(sizes={})
        for need, mb in ((1, 2000), (3, 3072)):
            self.assertEqual(self.run_runner(["true"], need_gb=need, env_extra=self.fit_env()).rc, 0)
            (e,) = self.shadow()
            self.assertEqual((e["known"], e["mb"], e["cores"]), (False, mb, 2))

    def test_fit_shadow_counts_the_other_runs(self):
        self.held_by(0, "other", "npm test")
        sizes = {self.KEY: [1000, 1], SLUG + " npm test": [9000, 3]}
        run = lambda: self.run_runner(["true"], slots=3, env_extra=self.fit_env())  # noqa: E731
        self.fit_file(sizes=sizes, jobs={"other": [8500, 1]})
        self.assertEqual(run().rc, 0)
        self.assertEqual(self.shadow()[0]["fit"], [])              # it has nearly all of its memory
        self.fit_file(sizes=sizes)                                 # started since the sample: all of it to come
        self.assertEqual(run().rc, 0)
        self.assertEqual(self.shadow()[0]["fit"], ["memory"])

    def test_fit_shadow_counts_a_run_above_this_clients_slots(self):
        self.held_by(9, "other", "npm test")
        self.fit_file(sizes={self.KEY: [1000, 1], SLUG + " npm test": [9000, 3]})
        self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)
        self.assertEqual(self.shadow()[0]["fit"], ["memory"])

    def perl_module(self, name, body):
        """env for a runner that loads this module first."""
        lib = os.path.join(self.d, "lib")
        os.makedirs(lib, exist_ok=True)
        wfile(os.path.join(lib, name + ".pm"), "package %s;\nno warnings;\n%s\n1;\n" % (name, body))
        return dict(self.fit_env(), PERL5OPT="-I%s -M%s" % (lib, name))

    def test_fit_shadow_time_is_part_of_the_slot_wait(self):
        """A slow shadow (1.5 s here) comes out of the wait's 4 s, not on top of them."""
        env = self.perl_module("SlowShadow", "use JSON::PP (); my $encode = \\&JSON::PP::encode;\n"
                               "*JSON::PP::encode = sub { open my $m, '>>', '%s/slow'; print $m 'x'; close $m;\n"
                               "select undef, undef, undef, 1.5; $encode->(@_) };" % self.d)
        self.holding("0")
        r = self.run_runner(["true"], wait_min=4 / 60, env_extra=env)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(float(re.search(r" BUSY ([\d.]+)", r.err).group(1)), 5)
        with open(os.path.join(self.d, "slow")) as f:
            self.assertEqual(f.read(), "x")

    def test_fit_shadow_leaves_the_last_seconds_of_a_wait_alone(self):
        self.holding("0")
        self.assertEqual(self.run_runner(["true"], wait_min=2 / 60, env_extra=self.fit_env()).rc, 73)
        self.assertFalse(os.path.exists(os.path.join(self.root, "log", "fit-shadow.jsonl")))

    def test_the_start_of_the_command_is_written_beside_an_untouched_own(self):
        """rd-fitlog.py learns only from runs that reached their command: slots/<i>.started is not there in the
        setup, there once the command runs, attached and detached alike, and gone with the .own."""
        slot, seen = os.path.join(self.root, "slots", "0"), os.path.join(self.d, "setup.own")
        npm = os.path.join(self.bin, "npm")
        with open(npm) as f:
            fake = f.read()
        show = "ls -i '%s.own'; cat '%s.own'; cat '%s.started' 2>/dev/null" % (slot, slot, slot)
        wfile(npm, fake.replace("#!/bin/sh\n", "#!/bin/sh\n{ %s; } > '%s'\n" % (show, seen), 1))
        for kw in ({}, {"run_id": str(uuid.uuid4())}):
            shutil.rmtree(self.mirror, True)
            t = int(time.time())
            r = self.run_runner(["/bin/sh", "-c", show], **kw)
            self.assertEqual(r.rc, 0, r.err)
            with open(seen) as f:
                setup = f.read().splitlines()
            lines = r.out.splitlines()
            self.assertEqual((len(setup), len(lines)), (2, 3))
            if not kw:                                             # (a detached run's keeper writes its own .own)
                self.assertEqual(lines[:2], setup)
            label, epoch = lines[2].split(" ")
            self.assertIn("\tlabel=%s\t" % label, lines[1])
            self.assertGreaterEqual(int(epoch), t)
            self.wait_until(lambda: not os.path.exists(slot + ".started"))

    def test_a_signal_while_the_start_is_written_still_stops_the_run(self):
        env = self.perl_module("TermAtStart", "*CORE::GLOBAL::rename = sub ($$) { if ($_[1] =~ /\\.started$/) {\n"
                               "open my $m, '>>', '%s/hit'; print $m 'x'; close $m; kill 'TERM', $$ }\n"
                               "CORE::rename($_[0], $_[1]) };" % self.d)
        ran = os.path.join(self.d, "ran")
        for kw in ({}, {"run_id": str(uuid.uuid4())}):
            r = self.run_runner(["touch", ran], env_extra=env, **kw)
            self.assertNotEqual(r.rc, 0, r.err)
        self.assertFalse(os.path.exists(ran))
        with open(os.path.join(self.d, "hit")) as f:
            self.assertEqual(f.read(), "xx")

    def test_fit_shadow_a_sampled_run_that_ended_is_not_outside_work(self):
        for jobs, want in (({"gone": [100, 7.5]}, []), ({}, ["cpu"])):
            self.fit_file(busy=8, jobs=jobs)
            self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)
            self.assertEqual(self.shadow()[0]["fit"], want)

    def test_fit_shadow_changes_no_admission(self):
        """No room by measured use: today's rules still admit; room: they still wait, and the wait is recorded at
        most every 15 s."""
        self.fit_file(busy=100)
        r = self.run_runner(["true"], env_extra=self.fit_env(avail_mb=100, io=99))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(self.shadow()[0]["fit"], ["cpu", "memory", "disk"])
        self.fit_file()
        self.held_by(0, "other", "true")
        r = self.run_runner(["true"], wait_min=0.1, wait_every=1, env_extra=self.fit_env())
        self.assertEqual(r.rc, 73, r.err)
        self.assertEqual([(e["event"], e["wgate"], e["fit"]) for e in self.shadow()], [("waiting", "full", [])])

    def test_fit_shadow_without_a_usable_file_says_no_data(self):
        path = self.fit_file()
        with open(path) as f:
            good = f.read()

        elsewhere = os.path.join(self.d, "elsewhere.json")
        wfile(elsewhere, good)
        cases = {
            "missing": lambda: None, "symlink": lambda: os.symlink(elsewhere, path),
            "fifo": lambda: os.mkfifo(path), "directory": lambda: os.mkdir(path),
            "garbage": lambda: wfile(path, "{not json"), "deep": lambda: wfile(path, "[" * 5000),
            "a list": lambda: wfile(path, "[1]"), "wrong types": lambda: self.fit_file(typical="x"),
            "no cores": lambda: self.fit_file(cores=None), "stale": lambda: self.fit_file(t=int(time.time()) - 91),
            "future": lambda: self.fit_file(t=int(time.time()) + 500),
            "oversized": lambda: wfile(path, good + " " * 65536),
            "unreadable": lambda: (wfile(path, good), os.chmod(path, 0)),
        }
        for name, put in cases.items():
            with self.subTest(name):
                os.rmdir(path) if os.path.isdir(path) else os.path.lexists(path) and os.unlink(path)
                put()
                r = self.run_runner(["true"], env_extra=self.fit_env())
                self.assertEqual(r.rc, 0, r.err)
                self.assertNotIn("rr_runner.pl line", r.err)
                self.assertEqual([(e["event"], e["fit"]) for e in self.shadow()], [("admitted", "no-data")])

    def test_fit_shadow_log_is_never_written_through_a_planted_file(self):
        self.fit_file()
        os.makedirs(os.path.join(self.root, "log"))
        log, victim = os.path.join(self.root, "log", "fit-shadow.jsonl"), os.path.join(self.d, "victim")
        wfile(victim, "")
        for plant in (lambda: os.symlink(victim, log), lambda: os.mkfifo(log)):
            plant()
            self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)
            self.assertEqual(len(self.shadow()), 1)
        self.assertEqual(os.path.getsize(victim), 0)
        os.mkdir(log)                                              # cannot be written at all: the run goes on
        self.assertEqual(self.run_runner(["true"], env_extra=self.fit_env()).rc, 0)

    def test_rr_proc_counts_only_under_the_test_harness(self):
        """Round-2/3: RR_PROC (a fake /proc) is honoured only with RR_TEST=1, so a worker's inherited
        environment never redirects the readings (here: the node heap sized from MemTotal)."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 8000000 kB\nMemAvailable: 4000000 kB\n")
        show = ["/bin/sh", "-c", 'printf "%s" "$NODE_OPTIONS"']
        kw = dict(RR_OS="linux", RR_PROC=proc)
        self.assertEqual(self.run_runner(show, env_extra=kw).out, "--max-old-space-size=5468")
        r = self.run_runner(show, env_extra=dict(kw, RR_TEST=""))
        self.assertEqual(r.rc, 0, r.err)
        self.assertNotEqual(r.out, "--max-old-space-size=5468")             # the fake was not read

    def test_a_helper_fork_hit_by_the_runners_signal_never_writes_a_second_row(self):
        """2026-11-13: 15 run ids on hp had two identical runs.log rows (all abandoned-setup in a store
        clone). A helper fork (run_cmd / spawn / node -v) that receives the runner's INT/TERM/HUP handler
        before it resets it - perl's pending-signal flag survives fork - died into main()'s eval and
        ran finish() a second time. Forced here: the first helper child gets a HUP at once."""
        lib = os.path.join(self.d, "lib")
        os.makedirs(lib)
        with open(os.path.join(lib, "RRForkHup.pm"), "w") as f:
            f.write("package RRForkHup;\nBEGIN { *CORE::GLOBAL::fork = sub () { my $p = CORE::fork();\n"
                    "  if (defined $p && !$p && mkdir($ENV{RR_T_FORKHUP})) { kill 'HUP', $$; "
                    "select(undef, undef, undef, 0.5) } $p } }\n1;\n")
        flag = os.path.join(self.d, "forked-once")
        r = self.run_runner(["true"], run_id=str(uuid.uuid4()),
                            env_extra={"PERL5OPT": "-I%s -MRRForkHup" % lib, "RR_T_FORKHUP": flag})
        self.assertTrue(os.path.isdir(flag), r.err)                        # the injected HUP did fire
        rows = self.runs_log()
        self.assertEqual(len(rows), 1, rows)
        self.assertTrue(os.path.isdir(os.path.join(self.root, "slots")), r.err)

    # ------------------------------------------------- 2026-11-11: hung jobs, owners, queue lines
    def alive(self, pid):
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    def test_main_exit_returns_promptly_despite_a_leftover_holding_stdout(self):
        """The command's main process exits while a child it left behind keeps stdout open: the run
        ends after exit_grace (the group is TERMed), with the main's rc, the slot released."""
        pidf = os.path.join(self.d, "leftover")
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", "(sleep 60; echo late) & echo $! > %s; echo main-done; exit 4"
                             % pidf], exit_grace=1, timeout=30)
        self.assertEqual(r.rc, 4, r.err)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("main-done", r.out)
        self.assertNotIn("late", r.out)
        self.assertIn("%s EXIT 4" % self.nonce, r.err)
        with open(pidf) as f:
            pid = int(f.read())
        end = time.time() + 5
        while self.alive(pid) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(self.alive(pid), "the leftover child was not killed")
        self.assertFalse(os.path.exists(os.path.join(self.root, "slots", "0.who")))
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:     # the slot lock is free
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_leftover_that_left_the_group_cannot_hold_the_session(self):
        """A child that setsid()s out of the group (no group kill reaches it) still only holds our
        relay pipe: we stop reading it a few seconds after the grace, and exit."""
        pidf = os.path.join(self.d, "escaped")
        script = ("/usr/bin/python3 -c 'import os,time,sys; os.setsid(); open(sys.argv[1],\"w\").write(str(os.getpid())); "
                  "time.sleep(60)' %s & sleep 0.5; echo done" % pidf)
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", script], exit_grace=1, timeout=30)
        took = time.time() - t0
        try:
            self.assertEqual(r.rc, 0, r.err)
            self.assertIn("done", r.out)
            self.assertLess(took, 20)                                   # grace 1 + TERM, KILL 10 s later
        finally:
            with open(pidf) as f:
                os.kill(int(f.read()), 9)

    def test_no_grace_wait_when_nothing_is_left(self):
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", "echo hi"], exit_grace=30)
        self.assertEqual((r.rc, r.out), (0, "hi\n"))
        self.assertLess(time.time() - t0, 10)

    def test_wall_clock_cap_kills_the_group_and_exits_124(self):
        pidf = os.path.join(self.d, "child")
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", "sleep 60 & echo $! > %s; echo started; sleep 60" % pidf],
                            timeout_s=1, timeout=30)
        self.assertEqual(r.rc, 124, r.err)
        self.assertLess(time.time() - t0, 15)
        own = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce + " ")]
        self.assertIn(self.nonce + " TIMEOUT 1", own)
        self.assertEqual(own[-1], self.nonce + " EXIT 124")
        with open(pidf) as f:
            pid = int(f.read())
        end = time.time() + 5
        while self.alive(pid) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(self.alive(pid))
        self.assertIn("outcome=timeout rc=124", self.runs_log()[-1])
        self.assertEqual(self.run_runner(["true"], timeout_s=0).rc, 0)       # 0 = no cap

    def test_owner_tag_in_own_file_title_and_env(self):
        own = os.path.join(self.root, "slots", "0.own")
        seen = {}

        def act(p):
            self.wait_for(own)
            with open(own) as f:
                seen["own"] = f.read()
            with open(os.path.join(self.root, "slots", "0.who")) as f:
                seen["who"] = f.read()
            seen["ps"] = subprocess.run(["ps", "-o", "command=", "-p", str(p.pid)],
                                        capture_output=True, text=True).stdout
        owner = {"id": "session:abc-123", "name": "billing; rm -rf / $(x)", "client": "macbook"}
        r = self.run_runner(["/bin/sh", "-c", 'echo "o=$RRUN_OWNER"; sleep 2'], action=act, owner=owner)
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn("o=session:abc-123\n", r.out)
        f = dict(x.split("=", 1) for x in seen["own"].rstrip("\n").split("\t"))
        self.assertEqual((f["id"], f["name"], f["client"]), ("session:abc-123", "billing rm -rf / x", "macbook"))
        self.assertEqual(f["pid"], seen["who"].split()[2])
        self.assertTrue(f["cmd"].startswith("/bin/sh -c echo"))
        self.assertRegex(seen["who"], r"^%s \d+ \d+ %s\n$" % (re.escape(SLUG), WT))   # .who keeps 4 fields
        # the title is cut to the runner's original argv length here (`perl rr_runner.pl`; the real
        # loader's `perl -e <loader>` leaves plenty of room)
        self.assertIn("rrun-runner owner=session:abc-123 window=billing_rm_-rf_/_x", seen["ps"])
        self.assertFalse(os.path.exists(own))                                # removed with the slot

    def test_slot_wait_repeats_with_position_and_holder_owner(self):
        slots = os.path.join(self.root, "slots")
        os.makedirs(slots)
        wfile(os.path.join(slots, "0.who"), "other-repo %d 1 aaaaaaaaaaaa\n" % (time.time() - 42))
        wfile(os.path.join(slots, "0.own"), "id=session:x\tname=ops window\tclient=m\tstart=1\tpid=1\tcmd=x\n")
        os.makedirs(os.path.join(self.root, "wait"))
        wfile(os.path.join(self.root, "wait", str(os.getpid())), "%.3f\n" % (time.time() - 5))   # ahead of us
        wfile(os.path.join(self.root, "wait", "999999"), "1.0\n")                              # dead: dropped
        with open(os.path.join(slots, "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            r = self.run_runner(["true"], wait_min=0.04, wait_every=0.5)
        self.assertEqual(r.rc, 73)
        waits = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce + " WAIT")]
        self.assertGreaterEqual(len(waits), 3, r.err)
        self.assertRegex(waits[0], r" WAIT holder=other-repo age=4\d busy=1 slots=1 ahead=1 howner=ops_window$")
        self.assertFalse(os.path.exists(os.path.join(self.root, "wait", "999999")))
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "wait"))), [str(os.getpid())])   # ours gone

    def test_a_run_that_waited_on_another_worker_keeps_its_place_in_this_line(self):
        """A run a Mover brought here, or one another worker refused, joined the back of this worker's line and
        waited a second full time (2026-12-24: three windows lost about an hour each). Its place dates from
        when it first asked the pool for a slot (header queued_s), so only a run that asked before it is ahead."""
        slots = os.path.join(self.root, "slots")
        os.makedirs(slots)
        wfile(os.path.join(slots, "0.who"), "other-repo %d 1 aaaaaaaaaaaa\n" % (time.time() - 42))
        os.makedirs(os.path.join(self.root, "wait"))
        wfile(os.path.join(self.root, "wait", str(os.getpid())), "%.3f\n" % (time.time() - 300))   # asked 5 min ago

        def ahead(**header):
            r = self.run_runner(["true"], wait_min=0.02, wait_every=0.5, **header)
            self.assertEqual(r.rc, 73, r.err)
            waits = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce + " WAIT")]
            return int(re.search(r" ahead=(\d+)", waits[0]).group(1))
        with open(os.path.join(slots, "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(ahead(), 1)                    # its first worker: it asked just now
            self.assertEqual(ahead(queued_s=600.5), 0)      # asked 10 min ago on another worker: before the 5-min one
            self.assertEqual(ahead(queued_s=100), 1)        # asked 100 s ago: still behind it
        for bad in ("soon", "-5", "1e9", ""):               # the client's number or nothing: never a guess
            r = self.run_runner(["true"], queued_s=bad)
            self.assertEqual(r.rc, 65, (bad, r.err))
            self.assertIn("bad queued_s", r.err)

    def test_run_log_one_line_per_run_no_secrets(self):
        r = self.run_runner(["/bin/sh", "-c", "exit 3", "-e", "PGPASSWORD=hunter2", "--env=TOK=sek",
                             "-eK=v2", "SECRET=s3", "--db-password=pw"], env={"API_KEY": "envsek"})
        self.assertEqual(r.rc, 3, r.err)
        os.unlink(os.path.join(self.mirror, "node_modules", ".rr-deps-stamp"))   # force npm ci
        shutil.rmtree(os.path.join(self.root, "deps"))                          # (not the store)
        self.run_runner(["true"], env={"FAKE_NPM_FAIL": "1"})
        self.run_runner(["true"], repo_slug="nope")
        self.run_runner(["true"], go=False, hb_timeout=1, timeout=20)
        lines = self.runs_log()
        self.assertEqual(len(lines), 4, lines)
        self.assertRegex(lines[0], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4} repo=%s wt=%s "
                         r"sha=%s outcome=rc=3 prepare_s=\d+\.\d cmd_s=\d+\.\d argv=/bin/sh -c exit 3 "
                         % (SLUG.replace(".", r"\."), WT, self.sha[:12]))
        for secret in ("hunter2", "sek", "v2", "s3", "pw", "envsek", "API_KEY"):
            self.assertNotIn(secret, "\n".join(lines))
        self.assertIn("-e <redacted> --env=<redacted> -e<redacted> SECRET=<redacted> "
                      "--db-password=<redacted>", lines[0])
        self.assertIn("outcome=deps-failed", lines[1])
        self.assertIn("cmd_s=-", lines[1])
        self.assertIn("outcome=refused rc=69", lines[2])
        self.assertIn("outcome=abandoned-setup", lines[3])     # the client left before GO (was "lost")
        st = os.stat(os.path.join(self.root, "log"))
        self.assertEqual(st.st_mode & 0o777, 0o700)
        self.assertEqual(os.stat(os.path.join(self.root, "log", "runs.log")).st_mode & 0o777, 0o600)
        # long argv is cut at 120 chars
        self.run_runner(["true", "x" * 500])
        self.assertLess(len(self.runs_log()[-1].split("\t")[0].split(" argv=", 1)[1]), 130)

    def test_run_log_rotates_and_never_writes_through_links(self):
        logdir = os.path.join(self.root, "log")
        os.makedirs(logdir)
        big = os.path.join(logdir, "runs.log")
        with open(big, "w") as f:
            f.write("old\n" * 1_300_000)               # > 5 MB
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        with open(big + ".1") as f:
            self.assertTrue(f.read().startswith("old\n"))
        self.assertEqual(len(self.runs_log()), 1)
        victim = os.path.join(self.d, "victim")
        wfile(victim, "precious\n")
        os.unlink(big)
        os.symlink(victim, big)
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        os.unlink(big)
        os.link(victim, big)
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        with open(victim) as f:
            self.assertEqual(f.read(), "precious\n")
        self.assertEqual(len(self.runs_log()), 1)
        # an unwritable log never fails the run
        shutil.rmtree(logdir)
        wfile(logdir, "not a dir")
        self.assertEqual(self.run_runner(["true"]).rc, 0)

    # ------------------------------------------------------------------ ~/rr hardening
    def test_root_excluded_from_time_machine_once_and_spotlight(self):
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        tm = [c for c in self.calls() if c.startswith("tmutil")]
        self.assertEqual(tm, ["tmutil addexclusion " + self.root])   # sticky: once, via marker
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".metadata_never_index")))
        # a failing tmutil is not retried every run either
        os.remove(os.path.join(self.root, ".rr-tm-excluded"))
        wfile(os.path.join(self.bin, "tmutil"), "#!/bin/sh\necho t >> '%s'\nexit 1\n" % self.log)
        self.run_runner(["true"])
        self.run_runner(["true"])
        self.assertEqual(self.calls().count("t"), 1)

    def test_symlinked_mirror_or_deps_dir_refused(self):
        outside = os.path.join(self.d, "outside")
        os.makedirs(outside)
        os.makedirs(os.path.join(self.root, "w2"))
        os.symlink(outside, self.mirror)
        r = self.run_runner(["true"])
        self.assertEqual(r.rc, 65, r.err)
        self.assertIn("is a symlink", r.err)
        self.assertEqual(os.listdir(outside), [])
        os.unlink(self.mirror)
        # a tracked symlinked dir used as a deps dir must not send npm ci outside the mirror
        wfile(os.path.join(outside, "package.json"), "{}")
        wfile(os.path.join(outside, "package-lock.json"), "{}")
        os.symlink(outside, os.path.join(self.src, "dep"))
        self.git("-C", self.src, "add", "dep")
        self.git("-C", self.src, "commit", "-qm", "dep link")
        self.git("-C", self.src, "push", "-q", os.path.join(self.root, "git", SLUG + ".git"), "HEAD:refs/heads/y")
        self.sha = self.git("-C", self.src, "rev-parse", "HEAD").strip()
        marker = os.path.join(self.d, "ran")
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], stamps={"dirs": ["", "dep"]})
        self.assertEqual(r.rc, 65, r.err)
        self.assertIn("resolves outside the mirror", r.err)
        self.assertFalse(os.path.exists(os.path.join(outside, "node_modules")))
        self.assertFalse(os.path.exists(marker))

    def test_who_rewritten_right_after_flock_with_pid(self):
        os.makedirs(os.path.join(self.root, "slots"))
        wfile(os.path.join(self.root, "slots", "0.who"), "stale.repo 1 1\n")   # left by a -9'd run
        old = time.time() - 3600
        wfile(os.path.join(self.root, "slots", "0"), "")
        os.utime(os.path.join(self.root, "slots", "0"), (old, old))
        seen = {}

        def act(p):
            self.wait_for(os.path.join(self.root, "slots", "0.who"))
            end = time.time() + 10
            while True:
                with open(os.path.join(self.root, "slots", "0.who")) as f:
                    seen["who"] = f.read()
                if not seen["who"].startswith("stale") or time.time() > end:
                    break
                time.sleep(0.02)
            seen["lock"] = os.stat(os.path.join(self.root, "slots", "0")).st_mtime
            seen["who_m"] = os.stat(os.path.join(self.root, "slots", "0.who")).st_mtime
            p.stdin.close()
        self.run_runner(["true"], action=act, go=False)
        # 4th field = the mirror's wt12: the janitor protects that mirror only (rd_janitor ~/rr)
        self.assertRegex(seen["who"], r"^%s \d+ \d+ %s\n$" % (re.escape(SLUG), WT))
        self.assertGreater(seen["lock"], old + 60)           # lock mtime bumped
        self.assertGreaterEqual(int(seen["who_m"]), int(seen["lock"]))


    # ------------------------------------------------------------------ share switch (rented workers)
    NICK = dict(RR_SYSCTL_hw_logicalcpu="18", RR_SYSCTL_hw_ncpu="18", RR_SYSCTL_hw_memsize=str(64 << 30))
    AIR = dict(RR_SYSCTL_hw_logicalcpu="10", RR_SYSCTL_hw_ncpu="10", RR_SYSCTL_hw_memsize=str(16 << 30))

    def share(self, level, mac=None):
        """Point RR_SHARE_FILE at a file in the test dir with `level` (None = no file) -> env_extra. The
        machine is pinned (default: a Mac like nickmbp, 18 threads / 64 GB), so the level's caps never
        depend on the Mac running the suite."""
        f = os.path.join(self.d, "share")
        if level is None:
            if os.path.exists(f):
                os.unlink(f)
        else:
            wfile(f, level + "\n")
        return dict(mac or self.NICK, RR_SHARE_FILE=f)

    def test_share_switch_off_refuses_at_once_some_halves_slots_max_or_none_full(self):
        os.makedirs(os.path.join(self.root, "slots"))
        kw = self.share("off")
        t0 = time.time()
        r = self.run_runner(["true"], wait_min=1, env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 10)                       # no slot wait
        self.assertIn("%s UNAVAIL share=off" % self.nonce, r.err)
        self.assertEqual(self.calls(), [])                          # nothing prepared or run
        self.assertFalse(os.path.exists(os.path.join(self.root, "w2")))
        for junk in ("maybe", ""):                                  # a file that says nothing clear = off
            self.assertEqual(self.run_runner(["true"], env_extra=self.share(junk)).rc, 73, junk)
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            for level, rc in ((None, 0), ("max", 0), (" MAX ", 73), ("some", 73)):
                r = self.run_runner(["true"], slots=2, wait_min=0.02, env_extra=self.share(level))
                self.assertEqual(r.rc, rc, (level, r.err))          # some: 2 slots -> 1 (held)
            r = self.run_runner(["true"], slots=4, wait_min=0.02, env_extra=self.share("some"))
            self.assertEqual(r.rc, 0, r.err)                        # 4 -> 2: slot 1 is free
        with open(os.path.join(self.root, "slots", "heavy-0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            hv = dict(slots=4, heavy_slots=2, cls="heavy", wait_min=0.02)
            self.assertEqual(self.run_runner(["true"], env_extra=self.share("max"), **hv).rc, 0)
            r = self.run_runner(["true"], env_extra=self.share("some"), **hv)
            self.assertEqual(r.rc, 73, r.err)                       # heavy 2 -> 1 (held)
            hv["heavy_slots"] = 1
            self.assertEqual(self.run_runner(["true"], env_extra=self.share("some"), **hv).rc, 73)   # min 1, held

    def test_share_switched_off_while_waiting_for_a_slot_moves_on(self):
        os.makedirs(os.path.join(self.root, "slots"))
        kw = self.share("max")

        def act(p):
            end = time.time() + 10
            while b" WAIT " not in b"".join(self.err_so_far) and time.time() < end:
                time.sleep(0.05)
            self.share("off")
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            t0 = time.time()
            r = self.run_runner(["true"], wait_min=5, action=act, env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 20)
        self.assertIn("%s UNAVAIL share=off" % self.nonce, r.err)

    def mac_docker(self):
        """Fake Mac worker: docker `info` answers only while $d/engine-up exists; colima start creates
        it (unless $d/colima-fail; sleeps $d/colima-sleep s first), colima stop removes it."""
        log = os.path.join(self.d, "mac.log")
        docker, colima = os.path.join(self.bin, "macdocker"), os.path.join(self.bin, "fakecolima")
        wfile(docker, '#!/bin/sh\necho "docker $*" >> %s\ncase "$1" in info) [ -f %s/engine-up ] || exit 1 ;; esac\nexit 0\n'
              % (log, self.d))
        wfile(colima, '#!/bin/sh\necho "colima $*" >> {l}\ncase "$1" in\n'
              '  start) [ -f {d}/colima-sleep ] && sleep "$(cat {d}/colima-sleep)"\n'
              '         [ -f {d}/colima-fail ] && {{ echo "boom: rosetta" >&2; exit 1; }}\n'
              '         touch {d}/engine-up ;;\n'
              '  stop) rm -f {d}/engine-up ;;\nesac\nexit 0\n'.format(l=log, d=self.d))
        os.chmod(docker, 0o755)
        os.chmod(colima, 0o755)
        self.maclog = log
        return dict(RR_OS="darwin", RR_REAL_DOCKER=docker, RR_COLIMA=colima,
                    RR_COLIMA_SOCK=os.path.join(self.d, "no-sock"))

    def mac_calls(self, prefix):
        if not os.path.exists(self.maclog):
            return []
        with open(self.maclog) as f:
            return [ln for ln in f.read().splitlines() if ln.startswith(prefix)]

    # ---------------------------------------------------- share levels: caps, memory guard, owner stop
    def test_memory_guard_refuses_a_new_job_at_once_on_a_mac(self):
        """macOS memory pressure up, or free memory under the floor after the job's need: 73 + UNAVAIL
        memory before anything is prepared (the client moves on); Linux never has the guard."""
        for extra in ({"RR_SYSCTL_kern_memorystatus_vm_pressure_level": "4"},
                      {"RR_SYSCTL_kern_memorystatus_vm_pressure_level": "2"},
                      {"RR_SYSCTL_kern_memorystatus_level": "30"}):           # 16 GB: 4.8 GB free - 2 < 3.2
            kw = dict(self.share("medium", self.AIR), RR_OS="darwin", **extra)
            t0 = time.time()
            r = self.run_runner(["true"], need_gb=2, wait_min=1, env_extra=kw)
            self.assertEqual(r.rc, 73, (extra, r.err))
            self.assertLess(time.time() - t0, 10)
            self.assertIn("%s UNAVAIL memory" % self.nonce, r.err)
            self.assertIn("owner needs its memory now", r.err)
            self.assertNotIn("%s READY" % self.nonce, r.err)
            self.assertEqual(self.calls(), [])                              # nothing prepared or run
        kw = dict(self.share("medium", self.AIR), RR_OS="darwin", RR_SYSCTL_kern_memorystatus_level="30")
        self.assertEqual(self.run_runner(["true"], need_gb=1, env_extra=kw).rc, 0)   # a 1 GB job still fits
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 16000000 kB\nMemAvailable: 8000000 kB\n")
        wfile(os.path.join(proc, "cpuinfo"), "processor : 0\n")
        kw = dict(self.share("medium"), RR_OS="linux", RR_PROC=proc, RR_SYSCTL_kern_memorystatus_vm_pressure_level="4")
        self.assertEqual(self.run_runner(["true"], env_extra=kw).rc, 0)

    def test_a_busy_mac_waits_but_a_mac_under_pressure_refuses(self):
        """A full worker is waited for; memory pressure is never queued behind (share_gate runs on every pass
        of the slot wait, the same as a share switched off while waiting)."""
        os.makedirs(os.path.join(self.root, "slots"))
        kw = dict(self.share("high", self.AIR), RR_OS="darwin")
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            r = self.run_runner(["true"], slots=1, wait_min=0.03, env_extra=kw)
            self.assertEqual(r.rc, 73, r.err)
            self.assertIn("%s BUSY" % self.nonce, r.err)                     # waited its budget, busy
            self.assertNotIn("UNAVAIL", r.err)
            t0 = time.time()
            r = self.run_runner(["true"], slots=1, wait_min=1, env_extra=dict(
                kw, RR_SYSCTL_kern_memorystatus_vm_pressure_level="4"))
            self.assertIn("%s UNAVAIL memory" % self.nonce, r.err)          # refused at once, never queued
            self.assertLess(time.time() - t0, 10)

    def test_ram_cap_holds_a_new_job_while_the_jobs_use_it_up(self):
        """ram=4: this user's processes (the jobs) + the new job's need must fit under 4 GB, else it waits
        (gate=mem) like a full worker; under the cap it runs."""
        kw = dict(self.share("cpu=100 ram=4", self.AIR), RR_OS="darwin", RR_USED_MB="3000")
        r = self.run_runner(["true"], need_gb=2, wait_min=0.02, env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertIn("gate=mem", r.err)
        self.assertNotIn("UNAVAIL", r.err)                                  # waits, not refused
        kw["RR_USED_MB"] = "1500"
        self.assertEqual(self.run_runner(["true"], need_gb=2, env_extra=kw).rc, 0)
        kw = dict(self.share("medium", self.AIR), RR_OS="darwin", RR_USED_MB="9000")   # medium: 8 GB of 16
        self.assertEqual(self.run_runner(["true"], need_gb=1, wait_min=0.02, env_extra=kw).rc, 73)
        kw = dict(self.share(None, self.AIR), RR_OS="darwin", RR_USED_MB="90000")      # no switch: no cap
        self.assertEqual(self.run_runner(["true"], need_gb=1, env_extra=kw).rc, 0)

    def test_level_scales_slots_and_heavy_slots_by_cpu_and_ram(self):
        os.makedirs(os.path.join(self.root, "slots"))
        with open(os.path.join(self.root, "slots", "0"), "a") as l0, \
                open(os.path.join(self.root, "slots", "1"), "a") as l1:
            fcntl.flock(l0, fcntl.LOCK_EX)
            fcntl.flock(l1, fcntl.LOCK_EX)
            for level, rc in (("high", 0), ("medium", 0), ("cpu=75", 0), ("cpu=75 ram=4", 73), ("cpu=50 ram=6", 73)):
                r = self.run_runner(["true"], slots=4, wait_min=0.02, env_extra=self.share(level, self.AIR))
                self.assertEqual(r.rc, rc, (level, r.err))     # 4 slots: high 4, medium 3, 75 % 3, 4 GB 2, 50 % 2
        with open(os.path.join(self.root, "slots", "heavy-0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            hv = dict(slots=4, heavy_slots=2, cls="heavy", wait_min=0.02)
            # nickmbp (64 GB: its RAM holds 7 heavy jobs, so the fleet's 2): the share level's RAM cap lowers it
            self.assertEqual(self.run_runner(["true"], env_extra=self.share("ram=12"), **hv).rc, 0)   # 12 GB: 2
            r = self.run_runner(["true"], env_extra=self.share("ram=8"), **hv)
            self.assertEqual(r.rc, 73, r.err)                                # 8 GB: 1 heavy (held)
            r = self.run_runner(["true"], env_extra=self.share("high", self.AIR), **hv)
            self.assertEqual(r.rc, 73, r.err)                                # the Air (16 GB): its RAM holds 1 (held)
        t0 = time.time()
        r = self.run_runner(["true"], env_extra=self.share("cpu=100 ram=4", self.AIR), slots=4, heavy_slots=1,
                            cls="heavy", wait_min=5)
        self.assertEqual(r.rc, 73, r.err)                                    # 4 GB: no heavy slot at all ...
        self.assertIn("%s UNAVAIL ram-cap" % self.nonce, r.err)             # ... refused, never a 5 min wait
        self.assertLess(time.time() - t0, 10)
        self.assertNotIn(" WAIT ", r.err)

    def test_cpu_share_follows_the_level(self):
        """Each test job gets cores / slots workers: the level's cores over the level's slots."""
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "cpuinfo"), "".join("processor\t: %d\n\n" % i for i in range(16)))
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 33554432 kB\nMemAvailable: 16000000 kB\n")
        for level, want in ((None, 2), ("high", 2), ("medium", 2), ("cpu=100 ram=4", 8), ("cpu=25", 2),
                            ("cpu=50 ram=2", 8)):
            open(self.log, "w").close()
            r = self.run_runner(["npx", "vitest", "run"], slots=8,
                                env_extra=dict(self.share(level), RR_OS="linux", RR_PROC=proc))
            self.assertEqual(r.rc, 0, r.err)
            got = [c for c in self.calls() if c.startswith("npx ")][-1]
            self.assertEqual(got, "npx vitest run --maxWorkers=%d" % want, level)

    def test_node_heap_stays_under_the_ram_cap(self):
        proc = os.path.join(self.d, "proc")
        os.makedirs(proc)
        wfile(os.path.join(proc, "meminfo"), "MemTotal: 32000000 kB\nMemAvailable: 16000000 kB\n")
        show = ["/bin/sh", "-c", 'printf "%s" "$NODE_OPTIONS"']
        for level, want in ((None, 12288), ("cpu=100 ram=4", 3072), ("ram=1", 1024), ("medium", 11718)):
            r = self.run_runner(show, env_extra=dict(self.share(level), RR_OS="linux", RR_PROC=proc))
            self.assertEqual(r.out, "--max-old-space-size=%d" % want, (level, r.err))

    def test_owner_stop_refuses_a_job_before_go_like_share_off(self):
        """rd-worker-mac's USR1 (the owner's Off now): a run that has not started is refused (73 + UNAVAIL
        share=off), so the client moves on and nothing ran."""
        os.makedirs(os.path.join(self.root, "slots"))

        def usr1(p):
            end = time.time() + 10
            while b" WAIT " not in b"".join(self.err_so_far) and time.time() < end:
                time.sleep(0.05)
            p.send_signal(signal.SIGUSR1)
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            t0 = time.time()
            r = self.run_runner(["true"], slots=1, wait_min=5, action=usr1, env_extra=self.share("high"))
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 20)
        self.assertIn("%s UNAVAIL share=off" % self.nonce, r.err)
        self.assertIn("owner stopped its jobs", r.err)
        self.assertNotIn("%s STARTED" % self.nonce, r.err)

    def test_owner_stop_ends_a_running_command_as_interrupted(self):
        marker = os.path.join(self.d, "began")

        def usr1(p):
            self.wait_for(marker, 20)
            p.send_signal(signal.SIGUSR1)
        t0 = time.time()
        r = self.run_runner(["/bin/sh", "-c", "touch %s; sleep 60; echo finished" % marker], action=usr1,
                            env_extra=self.share("high"), timeout=60)
        self.assertLess(time.time() - t0, 40)
        self.assertNotEqual(r.rc, 0, r.err)
        self.assertNotIn("finished", r.out)
        self.assertIn("interrupted rc=", self.runs_log()[-1])

    def test_mac_colima_on_the_air_is_sized_to_its_cores_and_ram_cap(self):
        for level, want in (("medium", "--cpu 7 --memory 8"), ("high", "--cpu 10 --memory 8"),
                            ("cpu=75 ram=4", "--cpu 7 --memory 4"), ("low", "--cpu 2 --memory 4")):
            kw = dict(self.mac_docker(), **self.share(level, self.AIR))
            if os.path.exists(os.path.join(self.d, "engine-up")):
                os.unlink(os.path.join(self.d, "engine-up"))
            r = self.run_runner(["true"], cls="db", env_extra=kw)
            self.assertEqual(r.rc, 0, r.err)
            self.assertEqual(self.mac_calls("colima start")[-1],
                             "colima start %s --disk 20 --vm-type vz --vz-rosetta" % want, level)

    def test_mac_db_job_starts_colima_sized_by_the_share_level(self):
        kw = dict(self.mac_docker(), **self.share("some"))
        marker = os.path.join(self.d, "ran")
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], cls="db", env_extra=kw)
        self.assertEqual(r.rc, 0, r.err)
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(self.mac_calls("colima start"),
                         ["colima start --cpu 9 --memory 18 --disk 20 --vm-type vz --vz-rosetta"])
        self.assertIn("starting Colima (9 CPU, 18 GB", r.err)
        self.assertTrue(os.path.exists(os.path.join(self.root, "state", "colima.started")))
        self.wait_until(lambda: not os.path.exists(os.path.join(self.root, "colima.lock")))
        # already running (also: started by hand): nothing to do
        r = self.run_runner(["true"], cls="db", env_extra=dict(kw, **self.share("max")))
        self.assertEqual((r.rc, len(self.mac_calls("colima start"))), (0, 1), r.err)
        os.unlink(os.path.join(self.d, "engine-up"))
        r = self.run_runner(["true"], cls="db", env_extra=dict(kw, **self.share(None)))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(self.mac_calls("colima start")[-1],
                         "colima start --cpu 12 --memory 24 --disk 20 --vm-type vz --vz-rosetta")

    def test_a_started_mac_vm_takes_its_time_from_the_mac_alone(self):
        """Lima sets the VM's clock to the Mac's; an internet time service beside it pulls the other way, and a
        database's now() then jumps back 0.1 s every few seconds."""
        r = self.run_runner(["true"], cls="db", env_extra=self.mac_docker())
        self.assertEqual(r.rc, 0, r.err)
        self.wait_until(lambda: self.mac_calls("colima ssh") and not os.path.exists(os.path.join(self.root, "colima.lock")))
        self.assertEqual([c.split()[1] for c in self.mac_calls("colima")][:2], ["start", "ssh"])
        self.assertIn("sudo sh -c systemctl disable --now systemd-timesyncd", self.mac_calls("colima ssh")[0])

    def test_the_vm_clock_is_held_on_the_macs_without_ever_going_back(self):
        """A database a few ms behind the Mac calls a job written with the Mac's time "not due yet". Behind: one step
        forward; ahead: the clock runs slower (a negative number), never a step back. One holder per Mac."""
        for gap, sign in ((-0.031, 1), (0.040, -1)):
            with self.subTest(gap=gap):
                kw = self.mac_docker()
                seen, up, looks = (os.path.join(self.d, n) for n in ("seen", "holders", "looks"))
                for f in (seen, up, looks):
                    wfile(f, "")
                guest = os.path.join(self.bin, "guest.py")
                wfile(guest, "import sys, time\ngap = %r\nopen(%r, 'a').write('up\\n')\nend = time.time() + 6\n"
                             "for l in sys.stdin:\n    if time.time() > end: break\n    if l.strip():\n"
                             "        open(%r, 'a').write(l); gap += int(l) / 1e6\n    else: open(%r, 'a').write('.')\n"
                             "    print(time.time() + gap, flush=True)\n" % (gap, up, seen, looks))
                with open(kw["RR_COLIMA"]) as f:
                    fake = f.read()
                wfile(kw["RR_COLIMA"], fake.replace("  stop)", '  ssh) case "$*" in *stdin*) exec %s %s ;; esac ;;\n  stop)'
                                                    % (sys.executable, guest)))
                wfile(os.path.join(self.d, "engine-up"), "")              # a VM that already runs is held too
                for _ in range(2):
                    r = self.run_runner(["true"], cls="db", env_extra=kw)
                    self.assertEqual(r.rc, 0, r.err)
                self.wait_until(lambda: os.path.getsize(seen))
                with open(seen) as f:
                    first = int(f.readline())
                self.assertGreater(first * sign, 0)
                self.assertAlmostEqual(first / 1e6, -gap, delta=0.005)
                log = os.path.join(self.root, "log", "clock.log")
                self.wait_until(lambda: os.path.exists(log) and os.path.getsize(log))
                with open(log) as f:
                    said = re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z gap_ms=(\S+) trip_ms=\S+ unseen_s=\S+\n", f.readline())
                self.assertAlmostEqual(float(said.group(1)) / 1e3, gap, delta=0.005)
                os.unlink(log)
                with open(up) as f:
                    self.assertEqual(f.read(), "up\n")
                time.sleep(7)                                             # the guest ends: the holder lets go
                self.assertGreater(os.path.getsize(looks), 30)            # 6 s, 3 readings a look: over 1.6 looks a second

    def test_a_vm_clock_that_is_ahead_is_right_again_in_half_a_second(self):
        """macOS stepped a Mac's clock back 53 ms and the database stayed ahead for a minute (2026-12-31)."""
        with open(RUNNER) as f:
            guest = f.read().split("my $guest = <<'PY';\n", 1)[1].split("\nPY\n", 1)[0]
        said = os.path.join(self.d, "ticks")
        wfile(os.path.join(self.d, "ctypes.py"),
              "import struct, time\ncreate_string_buffer = bytearray\nclass CDLL:\n    def __init__(self, n): pass\n"
              "    def adjtimex(self, b):\n        open(%r, 'a').write('%%d %%d %%f\\n' %% (struct.unpack_from('I', b)[0],\n"
              "            struct.unpack_from('l', b, 88)[0], time.monotonic()))\n" % said)
        r = subprocess.run([sys.executable, "-c", guest], input="\n-53000\n\n", capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": self.d}, timeout=30)
        self.assertEqual((r.returncode, len(r.stdout.split())), (0, 3), r.stderr)
        with open(said) as f:
            calls = [ln.split() for ln in f]
        self.assertEqual([c[:2] for c in calls], [["16384", "10000"], ["16384", "9000"], ["16384", "10000"]])
        slow = float(calls[2][2]) - float(calls[1][2])
        self.assertGreater(slow, 0.45)                                    # a tenth of it is about the gap
        self.assertLess(slow, 1.5)

    @unittest.skipIf(os.path.exists("/opt/homebrew/bin/colima"), "Homebrew's colima goes first")
    def test_a_mac_without_homebrew_uses_the_accounts_own_engine_at_its_own_size(self):
        kw = self.mac_docker()
        own = os.path.join(self.root, "tools-docker", "bin")
        os.makedirs(own)
        shutil.copy(kw["RR_REAL_DOCKER"], os.path.join(own, "docker"))
        shutil.copy(kw["RR_COLIMA"], os.path.join(own, "colima"))
        kw["RR_COLIMA"] = ""                                         # not the harness's stand-in: the real lookup
        shutil.copy(os.path.join(own, "docker"), os.path.join(own, "limactl"))
        script = os.path.join(os.path.dirname(RUNNER), "share", "mac-user-colima.sh")
        for _ in range(2):                                           # safe to run again
            subprocess.run(["/bin/sh", script, "4", "3", "10"], check=True, env={**os.environ, "RR_ROOT": self.root},
                           stdout=subprocess.DEVNULL)
        r = self.run_runner(["true"], cls="db", env_extra=dict(self.share("high", self.AIR), **kw))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(self.mac_calls("colima start"), ["colima start --cpu 4 --memory 3 --disk 10 --root-disk 10 "
                                                          "--vm-type vz --ssh-config=false"])

    def test_a_failed_run_leaves_no_container_in_the_accounts_own_engine(self):
        own = os.path.join(self.root, "tools-docker", "bin")
        os.makedirs(own)
        shutil.copy(os.path.join(self.bin, "docker"), os.path.join(own, "docker"))
        wfile(os.path.join(self.d, "ps.out"), "%s\n" % PG1)
        r = self.run_runner(["/bin/sh", "-c", "exit 7"], env_extra={"RR_REAL_DOCKER": os.path.join(own, "docker")})
        self.assertEqual(r.rc, 7, r.err)
        self.assertIn("docker rm -f -v " + PG1, self.calls())
        self.assertNotIn("KEPT", r.err)

    def test_mac_colima_failure_or_timeout_is_73_before_anything_runs(self):
        kw = self.mac_docker()
        marker = os.path.join(self.d, "ran")
        wfile(os.path.join(self.d, "colima-fail"), "")
        r = self.run_runner(["/bin/sh", "-c", "touch %s" % marker], cls="db", env_extra=kw)
        self.assertEqual(r.rc, 73, r.err)
        self.assertIn("%s UNAVAIL docker" % self.nonce, r.err)
        self.assertIn("colima start failed", r.err)
        self.assertNotIn("%s READY" % self.nonce, r.err)
        self.assertFalse(os.path.exists(marker))
        os.unlink(os.path.join(self.d, "colima-fail"))
        wfile(os.path.join(self.d, "colima-sleep"), "4")
        t0 = time.time()
        r = self.run_runner(["true"], cls="db", env_extra=dict(kw, RR_COLIMA_TIMEOUT="1"))
        self.assertEqual(r.rc, 73, r.err)
        self.assertLess(time.time() - t0, 4)                        # gave up; the start carries on
        self.assertIn("did not come up within 1 s", r.err)
        self.wait_for(os.path.join(self.d, "engine-up"))            # ... and finished in its own session
        self.assertEqual(self.run_runner(["true"], cls="db", env_extra=kw).rc, 0)

    def test_colima_only_on_a_mac_and_lazily_through_the_shim(self):
        kw = self.mac_docker()
        r = self.run_runner(["true"], cls="db", env_extra=dict(kw, RR_OS="linux"))
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(self.mac_calls("colima"), [])              # Linux worker: never
        r = self.run_runner(["true"], cls="db", env_extra=dict(kw, RR_COLIMA=os.path.join(self.d, "none")))
        self.assertEqual((r.rc, self.mac_calls("colima")), (0, []))  # no colima installed: as before
        r = self.run_runner(["true"], env_extra=kw)                 # normal job, no docker use
        self.assertEqual((r.rc, self.mac_calls("colima")), (0, []), r.err)
        r = self.run_runner(["/bin/sh", "-c", "docker ps; docker ps"], env_extra=kw)
        self.assertEqual(r.rc, 0, r.err)
        self.assertEqual(len(self.mac_calls("colima start")), 1)    # first docker call started it
        self.assertEqual([c for c in self.mac_calls("docker ps") if c == "docker ps"], ["docker ps", "docker ps"])

    def test_share_off_and_idle_stops_colima_at_job_end(self):
        kw = self.mac_docker()
        os.makedirs(os.path.join(self.root, "state"))
        wfile(os.path.join(self.root, "state", "colima.started"), "")
        wfile(os.path.join(self.d, "engine-up"), "")
        r = self.run_runner(["true"], env_extra=dict(kw, **self.share("max")))
        self.assertEqual((r.rc, self.mac_calls("colima")), (0, []), r.err)   # sharing: keep it
        os.makedirs(os.path.join(self.root, "slots"), exist_ok=True)
        with open(os.path.join(self.root, "slots", "3"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(self.run_runner(["true"], env_extra=dict(kw, **self.share("off"))).rc, 73)
            time.sleep(0.5)
            self.assertEqual(self.mac_calls("colima"), [])           # a slot is busy: not now
        self.assertEqual(self.run_runner(["true"], env_extra=dict(kw, **self.share("off"))).rc, 73)
        end = time.time() + 10
        while os.path.exists(os.path.join(self.root, "state", "colima.started")) and time.time() < end:
            time.sleep(0.05)
        self.assertEqual(self.mac_calls("colima"), ["colima stop"])
        self.assertFalse(os.path.exists(os.path.join(self.d, "engine-up")))
        self.wait_for_gone(os.path.join(self.root, "colima.lock"))

    def wait_for_gone(self, path, secs=10):
        end = time.time() + secs
        while os.path.exists(path):
            self.assertLess(time.time(), end, "timed out waiting for removal of " + path)
            time.sleep(0.05)


FAKE_D = r"""#!/bin/sh
printf '%%s\n' "docker $*" >> '%(log)s'
[ "$1" = compose ] && printf 'COMPOSE=%%s\n' "$COMPOSE_PROJECT_NAME" >> '%(log)s'
last=""; for a do last=$a; done
for a do
  if [ "$a" = inspect ]; then
    [ "$last" = flaky ] && { echo "Error response from daemon: i/o timeout" >&2; exit 1; }
    [ -f '%(objs)s'/"$last" ] || { echo "Error: No such object: $last" >&2; exit 1; }
    cat '%(objs)s'/"$last"; exit 0
  fi
done
[ "$1" = rm ] && [ $# -eq 1 ] && { echo '"docker rm" requires at least 1 argument.' >&2; exit 1; }
[ "$1" = stop ] && kill -TERM $$
case "$*" in
  "ps "*"label=rdocker.rrun="*) cat '%(dir)s/ps.out' 2>/dev/null ;;
  "ps "*"label=com.docker.compose.project="*) cat '%(dir)s/ps-compose.out' 2>/dev/null ;;
  "network ls "*"label=rdocker.rrun="*) printf '%(net)s\t\n' ;;
esac
exit 0
"""

ID_MINE, ID_OTHER, ID_CM, ID_V, ID_C1, ID_CK, ID_CC = ("%x" % k * 64 for k in range(1, 8))

SCOPE_SCRIPT = r'''
O=%(objs)s
echo "%(mine)s|${RRUN_DOCKER_LABEL#*=}|" > $O/mine
echo "%(other)s|0123456789abcdef0123456789abcdef|" > $O/other
echo "%(cm)s||$COMPOSE_PROJECT_NAME" > $O/cmine
echo "%(v)s||victim" > $O/victim
echo "abc123||$COMPOSE_PROJECT_NAME" > $O/shortid
printf '%(cc)s\t\n' > %(dir)s/ps-compose.out
docker rm -f mine other; echo "rc1=$?"
docker container remove -f -v other; echo "rc2=$?"
docker stop -t 5 gone; echo "rc3=$?"
docker rm -f gone; echo "rc4=$?"
docker rm -f flaky mine; echo "rc5=$?"
docker container prune -f; echo "rc6=$?"
docker container prune -f --filter "label=$RRUN_DOCKER_LABEL"; echo "rc7=$?"
docker system prune -af; echo "rc8=$?"
docker compose up -d; echo "rc9=$?"
docker compose -p victim down -v; echo "rc10=$?"
docker compose --workdir / -p victim down -v; echo "rc11=$?"
docker compose --project-name=x up; echo "rc12=$?"
docker compose -p=x up; echo "rc13=$?"
docker compose -vpvictim down -v; echo "rc13b=$?"
docker network create n1; echo "rc14=$?"
docker volume remove other; echo "rc15=$?"
docker kill cmine victim; echo "rc16=$?"
docker rm -f shortid; echo "rc17=$?"
docker rm; echo "rc18=$?"
docker stop mine; echo "rc19=$?"
echo "proj=$COMPOSE_PROJECT_NAME"
'''

class NodeDir(unittest.TestCase):
    """`sub node_dir`: which node a job's PATH starts with. The sub's own text, from the runner and from
    the pool probe (rd_pool.node_dir_pl), run with Homebrew and mise looked up in a temp dir."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="rr-node-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.brew = os.path.join(self.tmp, "brew", "opt", "node", "bin")

    def mise(self, script):
        p = os.path.join(self.tmp, ".local", "bin", "mise")
        os.makedirs(os.path.dirname(p))
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + script + "\n")
        os.chmod(p, 0o755)

    def node_dirs(self, rr_node=None):
        with open(RUNNER) as f:
            runner = re.search(r"(?ms)^sub node_dir \{.*?^\}\n", f.read()).group(0)
        got = []
        for sub in (runner, rd_pool.node_dir_pl()):
            for real, fake in (("/opt/homebrew", "brew"), ("/usr/local", "local"), ("/usr/bin/mise", "usr-mise")):
                sub = sub.replace(real, os.path.join(self.tmp, fake))
            env = {"HOME": self.tmp, "PATH": "/usr/bin:/bin"}
            if rr_node:
                env["RR_NODE"] = rr_node
            got.append(subprocess.run(["/usr/bin/perl", "-e", "my %h = (env => {});\n" + sub + "print node_dir() // '';"],
                                      env=env, capture_output=True, text=True, check=True).stdout)
        self.assertEqual(got[0], got[1], "the pool probe and the runner disagree")
        return got[0]

    def test_the_users_own_mise_node_wins_over_homebrews(self):
        os.makedirs(self.brew)
        self.mise("echo /own/25/bin/node")
        self.assertEqual(self.node_dirs(), "/own/25/bin")

    def test_without_an_own_mise_it_is_homebrews_node(self):
        os.makedirs(self.brew)
        self.assertEqual(self.node_dirs(), self.brew)

    def test_without_homebrews_node_it_is_mises(self):
        self.mise("echo /own/25/bin/node")
        self.assertEqual(self.node_dirs(), "/own/25/bin")

    def test_rr_node_wins(self):
        os.makedirs(self.brew)
        self.mise('[ "$3" = --tool ] && echo /asked/$4/bin/node || echo /own/25/bin/node')
        self.assertEqual(self.node_dirs(rr_node="22"), "/asked/node@22/bin")

    def test_a_broken_own_mise_leaves_homebrews_node(self):
        os.makedirs(self.brew)
        self.mise("echo 'mise ERROR broken' >&2; exit 1")
        self.assertEqual(self.node_dirs(), self.brew)


class DetachedRuns(RunnerTest):
    """Phase B (2026-11-11): a header run_id makes the run survive a lost link - a keeper owns the
    command and spools its output, a follower relays it, a later session reattaches."""

    def sp(self, rid, ext):
        return os.path.join(self.root, "spool", "%s.%s" % (rid, ext))

    def start(self, argv, go=True, **kw):
        rid = str(uuid.uuid4())
        h = self.header(argv, tar_len=0, run_id=rid, **kw)
        self.nonce = h["nonce"]
        js = json.dumps(h).encode()
        p = subprocess.Popen(["/usr/bin/perl", RUNNER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, env=self.env())
        st = {"out": b"", "err": b"", "go": False}
        lock = threading.Lock()

        def rd(name, f):
            while True:
                b = os.read(f.fileno(), 65536)
                if not b:
                    break
                st[name] += b
                if go and not st["go"] and (self.nonce + " READY\n").encode() in st["err"]:
                    st["go"] = True
                    try:
                        with lock:
                            p.stdin.write(b"GO\n")
                            p.stdin.flush()
                    except (OSError, ValueError):
                        pass
        with lock:
            p.stdin.write(b"%d\n" % len(js) + js)
            p.stdin.flush()
        ts = [threading.Thread(target=rd, args=(n, f), daemon=True) for n, f in (("out", p.stdout), ("err", p.stderr))]
        for t in ts:
            t.start()
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return p, rid, st, ts

    def attach(self, rid, out_off=0, err_off=0, nonce=None):
        js = json.dumps({"nonce": nonce or self.nonce, "attach": rid, "out_off": out_off,
                         "err_off": err_off}).encode()
        r = subprocess.run(["/usr/bin/perl", RUNNER], input=b"%d\n" % len(js) + js, capture_output=True,
                           env=self.env(), timeout=60)
        return Result(r.returncode, r.stdout.decode(), r.stderr.decode())

    def until(self, cond, secs=15, what="condition"):
        end = time.time() + secs
        while not cond():
            self.assertLess(time.time(), end, "timed out waiting for " + what)
            time.sleep(0.05)

    def started_err(self, st):
        """The command's stderr as a client counts it: after our STARTED line, minus status lines."""
        tag = (self.nonce + " STARTED\n").encode()
        rest = st["err"].split(tag, 1)[1] if tag in st["err"] else b""
        return b"".join(ln for ln in rest.splitlines(True) if not ln.startswith(self.nonce.encode()))

    def test_mirrors_live_in_w2_and_never_touch_an_old_runners_w(self):
        """An old client's runner uses ~/rr/w and knows no mirror lock: new runners keep out of it."""
        old = os.path.join(self.root, "w", "%s-%s" % (SLUG, WT))
        os.makedirs(old)
        wfile(os.path.join(old, "untouched"), "x")
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertTrue(os.path.isdir(os.path.join(self.mirror, ".git")) or os.path.isfile(os.path.join(self.mirror, ".git")))
        self.assertTrue(self.mirror.startswith(os.path.join(self.root, "w2") + os.sep))
        self.assertEqual(os.listdir(old), ["untouched"])
        self.assertTrue(os.path.exists(os.path.join(self.root, "w2", ".%s-%s.lock" % (SLUG, WT))))

    def test_lost_link_keeper_runs_on_and_a_reattach_gets_the_rest_and_the_rc(self):
        ready, go2 = os.path.join(self.d, "ready"), os.path.join(self.d, "go2")
        script = ("printf part1; echo e1 >&2; touch %s; while [ ! -e %s ]; do sleep 0.05; done; "
                  "printf part2; echo e2 >&2; exit 5" % (ready, go2))
        p, rid, st, ts = self.start(["/bin/sh", "-c", script])
        self.until(lambda: st["out"] == b"part1" and self.started_err(st) == b"e1\n", what="part1")
        p.kill()                                   # the link is gone: only the follower dies with it
        p.wait()
        self.assertTrue(os.path.exists(self.sp(rid, "lock")))
        # the slot names its live holder (the keeper), never the dead follower: the janitor, rd-doctor
        # and the probe trust a held slot's .who / .own only while that pid lives
        with open(os.path.join(self.root, "slots", "0.who")) as f:
            kpid = int(f.read().split()[2])
        with open(os.path.join(self.root, "slots", "0.own")) as f:
            self.assertIn("\tpid=%d\t" % kpid, f.read())
        self.assertNotEqual(kpid, p.pid)
        self.assertTrue(self.alive(kpid))
        open(go2, "w").close()
        r = self.attach(rid, out_off=len(st["out"]), err_off=len(self.started_err(st)))
        self.assertEqual(r.rc, 5, r.err)
        self.assertEqual(st["out"].decode() + r.out, "part1part2")              # every byte, once
        self.assertEqual([ln for ln in r.err.splitlines() if not ln.startswith(self.nonce)], ["e2"])
        own = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce)]
        self.assertEqual(own, [self.nonce + " ATTACHED", self.nonce + " EXIT 5"])
        line = self.runs_log()[-1]
        self.assertRegex(line, r"outcome=rc=5 .*\trun=%s owner=- cls=- wait_s=\d+\.\d exit_reason=fail setup=\S+ pred_s=\S+ client=\S+ pv=\S+ node=20 lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$" % rid)
        with open(os.path.join(self.root, "slots", "0")) as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)                      # slot released
        # the same run again after its end (another reattach): the rest from those offsets, then EXIT
        r2 = self.attach(rid, out_off=5, err_off=3)
        self.assertEqual((r2.rc, r2.out), (5, "part2"))

    def test_a_command_the_worker_stopped_has_no_result_of_its_own(self):
        """A restart (or the doctor) signals the keeper: the command's 129 / 143 is no verdict on the code."""
        ready = os.path.join(self.d, "ready")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s; exec sleep 60" % ready])
        self.wait_for(ready)
        p.kill()
        p.wait()
        with open(os.path.join(self.root, "slots", "0.who")) as f:
            os.kill(int(f.read().split()[2]), signal.SIGHUP)
        self.until(lambda: os.path.exists(self.sp(rid, "end")), 20, "the keeper's end")
        r = self.attach(rid)
        own = [ln for ln in r.err.splitlines() if ln.startswith(self.nonce)]
        self.assertEqual(own, [self.nonce + " ATTACHED",
                               self.nonce + " GONE the worker stopped it: a restart there, or its doctor"])

    def test_keeper_tolerates_detach_hb_s_without_a_client_then_cancels(self):
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; exec sleep 60" % pidf], detach_hb_s=2)
        self.wait_for(pidf)
        time.sleep(0.2)
        with open(pidf) as f:
            pid = int(f.read())
        p.kill()
        p.wait()
        # a follower relaying heartbeats (here: the .hb mtime it touches) keeps it going past 2 s
        end = time.time() + 4
        while time.time() < end:
            os.utime(self.sp(rid, "hb"))
            time.sleep(0.3)
        self.assertTrue(self.alive(pid), "cancelled while heartbeats still came")
        t0 = time.time()                            # now nobody: cancelled after ~2 s, not before
        time.sleep(1.0)
        self.assertTrue(self.alive(pid), "cancelled before detach_hb_s")
        self.until(lambda: not self.alive(pid), 20, "the cancel")
        self.assertGreater(time.time() - t0, 1.5)
        self.until(lambda: os.path.exists(self.sp(rid, "end")), 20, "the keeper's end")
        self.until(lambda: "outcome=lost rc=" in (self.runs_log() or [""])[-1], 10, "the run log")
        self.assertIn("exit_reason=lost setup=", self.runs_log()[-1])

    def test_a_silent_client_gets_detach_grace_s_and_collects_the_result_on_wake(self):
        """A sleeping laptop looks like silence: past detach_hb_s (an old client's whole tolerance) the
        command runs on for detach_grace_s, and the reattach after "wake" gets the rest and the real rc."""
        pidf, go2 = os.path.join(self.d, "pid"), os.path.join(self.d, "go2")
        script = ("echo $$ > %s; printf part1; while [ ! -e %s ]; do sleep 0.05; done; printf part2; exit 4"
                  % (pidf, go2))
        p, rid, st, ts = self.start(["/bin/sh", "-c", script], detach_hb_s=1, detach_grace_s=30)
        self.wait_for(pidf)
        self.until(lambda: st["out"] == b"part1", what="part1")
        with open(pidf) as f:
            pid = int(f.read())
        p.kill()                                    # the link is gone and no heartbeat comes
        p.wait()
        time.sleep(3)
        self.assertTrue(self.alive(pid), "cancelled after detach_hb_s although detach_grace_s was given")
        open(go2, "w").close()
        r = self.attach(rid, out_off=5)
        self.assertEqual((r.rc, r.out), (4, "part2"), r.err)
        self.until(lambda: "outcome=rc=4 " in (self.runs_log() or [""])[-1], 10, "the run log")

    def test_detach_grace_s_runs_out_then_the_command_is_cancelled_as_lost(self):
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; exec sleep 60" % pidf],
                                    detach_hb_s=1, detach_grace_s=3)
        self.wait_for(pidf)
        time.sleep(0.2)
        with open(pidf) as f:
            pid = int(f.read())
        p.kill()
        p.wait()
        t0 = time.time()
        time.sleep(1.8)
        self.assertTrue(self.alive(pid), "cancelled before detach_grace_s")
        self.until(lambda: not self.alive(pid), 20, "the cancel")
        self.assertGreater(time.time() - t0, 2.5)
        self.until(lambda: os.path.exists(self.sp(rid, "end")), 20, "the keeper's end")
        self.until(lambda: "outcome=lost rc=" in (self.runs_log() or [""])[-1], 10, "the run log")

    def test_an_interrupt_then_a_lost_link_gets_only_detach_hb_s(self):
        """INT means the client wanted it to stop (Ctrl-C, a tool's TERM): when its link then goes too,
        the long grace is not for this run."""
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "trap '' INT; echo $$ > %s; sleep 60 & wait; wait" % pidf],
                                    detach_hb_s=1, detach_grace_s=60)
        self.wait_for(pidf)
        time.sleep(0.2)
        with open(pidf) as f:
            pid = int(f.read())
        p.stdin.write(b".INT\n")
        p.stdin.flush()
        time.sleep(0.5)
        p.kill()
        p.wait()
        self.until(lambda: not self.alive(pid), 15, "the cancel after detach_hb_s")

    def attach_kill(self, rid):
        js = json.dumps({"nonce": self.nonce, "attach": rid, "out_off": 0, "err_off": 0, "kill": 1}).encode()
        r = subprocess.run(["/usr/bin/perl", RUNNER], input=b"%d\n" % len(js) + js, capture_output=True,
                           env=self.env(), timeout=60)
        return Result(r.returncode, r.stdout.decode(), r.stderr.decode())

    def test_a_kill_attach_stops_the_command_and_says_so_only_once_the_keeper_took_it(self):
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; exec sleep 60" % pidf], detach_grace_s=600)
        self.wait_for(pidf)
        time.sleep(0.2)
        with open(pidf) as f:
            pid = int(f.read())
        p.kill()
        p.wait()
        t0 = time.time()
        r = self.attach_kill(rid)
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn(self.nonce + " KILLED", r.err)
        self.assertLess(time.time() - t0, 10)
        self.until(lambda: not self.alive(pid), 15, "the command's end")
        self.until(lambda: os.path.exists(self.sp(rid, "end")), 20, "the keeper's end")
        self.until(lambda: "outcome=interrupted rc=" in (self.runs_log() or [""])[-1], 15, "the run log")
        r = self.attach_kill(rid)                   # it already ended: nothing runs under that id
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn(self.nonce + " KILLED", r.err)
        r = self.attach_kill(str(uuid.uuid4()))     # no record: not confirmed
        self.assertNotEqual(r.rc, 0)
        self.assertNotIn(" KILLED", r.err)

    def test_a_forged_kill_answer_is_never_taken_for_the_keepers(self):
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; exec sleep 60" % pidf], detach_grace_s=600)
        self.wait_for(pidf)
        time.sleep(0.2)
        with open(os.path.join(self.root, "slots", "0.who")) as f:
            kpid = int(f.read().split()[2])
        os.kill(kpid, signal.SIGSTOP)                # a keeper that cannot answer (yet)
        self.addCleanup(lambda: self.alive(kpid) and os.kill(kpid, signal.SIGCONT))
        with open(self.sp(rid, "ctl"), "a") as f:
            f.write("KILLED\nKILLED %s\n" % ("0" * 64))  # what the command could write there
        r = self.attach_kill(rid)
        os.kill(kpid, signal.SIGCONT)
        self.assertNotEqual(r.rc, 0, r.err)
        self.assertIn(self.nonce + " NOKILL", r.err)
        self.until(lambda: not self.alive(int(open(pidf).read())), 20, "the KILL taken after all")

    def test_a_kill_after_the_main_process_exited_skips_the_exit_grace(self):
        kid = os.path.join(self.d, "kid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "sleep 60 & echo $! > %s; exit 0" % kid],
                                    detach_grace_s=600, exit_grace=40)
        self.wait_for(kid)
        time.sleep(0.5)
        with open(kid) as f:
            pid = int(f.read())
        p.kill()
        p.wait()
        t0 = time.time()
        self.assertEqual(self.attach_kill(rid).rc, 0)
        self.until(lambda: not self.alive(pid), 20, "the leftover's end")
        self.assertLess(time.time() - t0, 20)

    def beat_until(self, p, path):
        """Heartbeats like a client's (the setup must not see a silent one) until `path` exists."""
        def beat():
            while not os.path.exists(path):
                try:
                    p.stdin.write(b".")
                    p.stdin.flush()
                except (OSError, ValueError):
                    return
                time.sleep(0.2)
        threading.Thread(target=beat, daemon=True).start()

    def test_a_follower_whose_client_went_silent_leaves_the_keeper_running(self):
        pidf = os.path.join(self.d, "pid")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; exec sleep 60" % pidf],
                                    hb_timeout=1, detach_grace_s=600)
        self.beat_until(p, pidf)
        self.wait_for(pidf)
        self.assertEqual(p.wait(15), 141)            # stdin open, nothing on it: that client is gone
        with open(pidf) as f:
            self.assertTrue(self.alive(int(f.read())))

    def test_a_numbered_int_sent_again_on_a_new_link_interrupts_once(self):
        ints, ready = os.path.join(self.d, "ints"), os.path.join(self.d, "ready")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "trap 'echo i >> %s' INT; touch %s; "
                                     "while :; do sleep 0.1; done" % (ints, ready)], detach_grace_s=600)
        self.wait_for(ready)
        p.stdin.write(b"INT 1\n")
        p.stdin.flush()
        self.until(lambda: os.path.exists(ints), 10, "the first INT")
        with open(self.sp(rid, "ctl"), "a") as f:
            f.write("INT 1\n")                     # what a reattached follower relays for the same Ctrl-C
        time.sleep(1.0)
        self.assertEqual(open(ints).read(), "i\n")
        p.stdin.write(b"INT\n")                     # an old client's plain INT still counts every time
        p.stdin.flush()
        self.until(lambda: open(ints).read() == "i\ni\n", 10, "the plain INT")

    def test_a_client_that_sent_kill_gets_its_exit_even_past_hb_timeout(self):
        ready = os.path.join(self.d, "ready")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "trap 'sleep 3; exit 7' TERM; touch %s; "
                                     "while :; do sleep 0.1; done" % ready], hb_timeout=1, detach_grace_s=600)
        self.beat_until(p, ready)
        self.wait_for(ready)
        p.stdin.write(b".KILL\n")
        p.stdin.flush()
        p.stdin.close()                              # no heartbeat after a KILL: it waits for EXIT
        self.assertEqual(p.wait(30), 7)
        for t in ts:
            t.join(5)
        self.assertIn((self.nonce + " EXIT 7").encode(), st["err"])

    def test_a_kill_the_follower_could_not_relay_still_ends_the_follow(self):
        """KILL lands in <id>.ctl or the follower leaves like any idle one (the client's kill attach is
        next); it never waits on a keeper that never heard it."""
        ready = os.path.join(self.d, "ready")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s; exec sleep 60" % ready],
                                    hb_timeout=1, detach_grace_s=600)
        self.beat_until(p, ready)
        self.wait_for(ready)
        os.unlink(self.sp(rid, "ctl"))
        os.symlink(os.path.join(self.d, "elsewhere"), self.sp(rid, "ctl"))   # the command can do this
        p.stdin.write(b".KILL\n")
        p.stdin.flush()
        p.stdin.close()
        self.assertEqual(p.wait(15), 141)

    def test_a_kill_line_with_go_in_the_same_read_starts_nothing(self):
        marker = os.path.join(self.d, "ran")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s" % marker], go=False)
        self.until(lambda: (self.nonce + " READY").encode() in st["err"], what="READY")
        p.stdin.write(b"GO\nKILL\n")
        p.stdin.flush()
        self.assertEqual(p.wait(20), 130, st["err"])
        for t in ts:
            t.join(5)
        self.assertNotIn(b" STARTED", st["err"])                   # the stop won before any spawn
        self.assertFalse(os.path.exists(marker))

    def test_results_are_held_until_the_client_could_return(self):
        """.rc / .norun are written future-dated to the client's last heartbeat + detach_grace_s + 10 min:
        every sweeper (old ones too) keeps a file whose result is younger than 10 min."""
        p, rid, st, ts = self.start(["/bin/sh", "-c", "exit 0"], detach_grace_s=1000)
        self.assertEqual(p.wait(30), 0)
        self.until(lambda: not self.keeper_holds(rid), 20, "the keeper's end")
        self.assertGreater(os.stat(self.sp(rid, "rc")).st_mtime, time.time() + 1000 + 500)
        q, rid2, st2, ts2 = self.start(["true"], go=False, detach_grace_s=1000)
        self.until(lambda: (self.nonce + " READY").encode() in st2["err"], what="READY")
        q.stdin.close()
        self.assertEqual(q.wait(20), 130)
        self.assertGreater(os.stat(self.sp(rid2, "norun")).st_mtime, time.time() + 1000 + 500)
        # and a later run's sweep keeps both
        r, rid3, st3, ts3 = self.start(["true"])
        self.assertEqual(r.wait(30), 0)
        self.until(lambda: not self.keeper_holds(rid3), 20, "the third run's end")
        self.assertTrue(os.path.exists(self.sp(rid, "out")) and os.path.exists(self.sp(rid2, "norun")))

    def test_runs_log_away_s_counts_the_seconds_without_a_client(self):
        go2 = os.path.join(self.d, "go2")
        started = os.path.join(self.d, "started")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s; while [ ! -e %s ]; do sleep 0.05; done"
                                     % (started, go2)], hb_timeout=1, detach_grace_s=60)
        self.beat_until(p, started)
        self.until(lambda: (self.nonce + " STARTED").encode() in st["err"], what="STARTED")
        p.kill()
        p.wait()
        time.sleep(3)
        os.utime(self.sp(rid, "hb"))                # the client is back (a reattach's heartbeat)
        time.sleep(0.5)
        open(go2, "w").close()
        self.until(lambda: os.path.exists(self.sp(rid, "end")), 20, "the keeper's end")
        self.until(lambda: rid in (self.runs_log() or [""])[-1], 15, "the run log")
        away = float(re.search(r" away_s=([\d.]+) peak_mb=", self.runs_log()[-1]).group(1))
        self.assertGreaterEqual(away, 2.5)
        self.assertLess(away, 6)
        self.assertEqual(self.run_runner(["true"]).rc, 0)
        self.assertRegex(self.runs_log()[-1], r" away_s=- peak_mb=")      # no run_id: no keeper, nothing to count

    def test_keeper_measures_the_commands_cpu(self):
        """A detached run's keeper supervises the command, so it takes the cpu_s reading."""
        p, rid, st, ts = self.start(["/usr/bin/perl", "-e", DEMAND])
        self.assertEqual(p.wait(60), 0, st["err"])
        self.until(lambda: "outcome=rc=0" in (self.runs_log() or [""])[-1], 15, "the run log")
        m = re.search(r" cpu_s=([\d.]+) away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$", self.runs_log()[-1])
        self.assertTrue(m, self.runs_log()[-1])
        self.assertGreaterEqual(float(m.group(1)), 0.5)

    def test_keeper_logs_the_commands_peak_mb(self):
        """A detached run's keeper is a fresh fork: its children's maxrss is the command's alone."""
        p, rid, st, ts = self.start(["/usr/bin/perl", "-e", HOLD200])
        self.assertEqual(p.wait(60), 0, st["err"])
        self.until(lambda: "outcome=rc=0" in (self.runs_log() or [""])[-1], 15, "the run log")
        self.assertGreaterEqual(int(peak_of(self.runs_log()[-1])), 150, self.runs_log()[-1])

    def test_kill_line_cancels_at_once_as_interrupted(self):
        ready = os.path.join(self.d, "ready")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s; exec sleep 60" % ready])
        self.wait_for(ready)
        t0 = time.time()
        p.stdin.write(b"..KILL\n")
        p.stdin.flush()
        p.stdin.close()                             # a deliberate stop also closes stdin
        self.assertEqual(p.wait(30), 143)
        for t in ts:
            t.join(5)
        self.assertLess(time.time() - t0, 20)
        self.assertIn((self.nonce + " EXIT 143").encode(), st["err"])
        self.until(lambda: "outcome=interrupted rc=143" in (self.runs_log() or [""])[-1], 10, "the run log")

    def test_reattach_before_go_stops_the_runner_and_says_norun(self):
        marker = os.path.join(self.d, "ran")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "touch %s" % marker], go=False)
        self.until(lambda: (self.nonce + " READY").encode() in st["err"], what="READY")
        r = self.attach(rid)
        self.assertEqual(r.rc, 0, r.err)
        self.assertIn(self.nonce + " NORUN", r.err)
        self.assertEqual(p.wait(20), 130)
        self.assertFalse(os.path.exists(marker))                 # never started
        self.assertFalse(os.path.exists(self.sp(rid, "lock")))   # nothing left to follow
        self.assertTrue(os.path.exists(self.sp(rid, "norun")))      # the runner's own signed record
        self.assertEqual(self.attach("not-a-uuid").rc, 65)

    def test_a_forged_result_file_is_ignored(self):
        ready, go2 = os.path.join(self.d, "ready"), os.path.join(self.d, "go2")
        script = "touch %s; while [ ! -e %s ]; do sleep 0.05; done; exit 3" % (ready, go2)
        p, rid, st, ts = self.start(["/bin/sh", "-c", script])
        self.wait_for(ready)
        wfile(self.sp(rid, "rc"), "rc=0 timeout=0 docker=0 mac=%s\n" % ("0" * 64))   # the command could
        time.sleep(0.6)
        self.assertIsNone(p.poll())                               # not taken for a result
        open(go2, "w").close()
        self.assertEqual(p.wait(20), 3)
        for t in ts:
            t.join(5)
        self.assertIn((self.nonce + " EXIT 3").encode(), st["err"])
        self.assertNotIn((self.nonce + " EXIT 0").encode(), st["err"])

    def test_spool_is_swept_10_min_after_the_end_or_1_h_untouched_never_a_live_one(self):
        d = os.path.join(self.root, "spool")
        os.makedirs(d)
        now = time.time()
        ids = {k: str(uuid.uuid4()) for k in ("old", "ended", "fresh", "live", "held", "side", "side_new")}
        exts = {"held": ("out", "err", "rc"), "side": ("st", "zz.tmp"), "side_new": ("st",)}
        for k, rid in ids.items():
            for ext in exts.get(k, ("out", "err", "hb", "ctl", "lock") + (("rc",) if k in ("ended", "fresh") else ())):
                path = os.path.join(d, "%s.%s" % (rid, ext))
                wfile(path, "")
                age = {"old": 7200, "ended": 900, "fresh": 60, "live": 7200, "held": 7200, "side": 7200,
                       "side_new": 60}[k]
                if k == "held" and ext == "rc":
                    age = -1800                     # future-dated: its client may still come back
                os.utime(path, (now - age, now - age))
        lk = open(os.path.join(d, ids["live"] + ".lock"))
        fcntl.flock(lk, fcntl.LOCK_EX)              # a keeper still holds it
        self.addCleanup(lk.close)
        p, rid, st, ts = self.start(["true"])
        self.assertEqual(p.wait(30), 0)
        self.until(lambda: not os.path.exists(os.path.join(d, ids["old"] + ".out")), 10, "the sweep")
        left = set(n.split(".")[0] for n in os.listdir(d))
        self.assertEqual(left, {ids["fresh"], ids["live"], ids["held"], ids["side_new"], rid})

    def test_docker_scope_only_this_runs_objects(self):
        objs = os.path.join(self.d, "objs")
        os.makedirs(objs)
        docker = os.path.join(self.d, "dbin", "docker")
        os.makedirs(os.path.dirname(docker))
        net = "e" * 64
        wfile(docker, FAKE_D % {"log": self.log, "objs": objs, "dir": self.d, "net": net})
        os.chmod(docker, 0o755)
        wfile(os.path.join(self.d, "ps.out"), "%s\t\n%s\t1\nshort\t\n" % (ID_C1, ID_CK))
        script = SCOPE_SCRIPT % {"objs": objs, "dir": self.d, "mine": ID_MINE, "other": ID_OTHER,
                                 "cm": ID_CM, "v": ID_V, "cc": ID_CC}
        r = self.run_runner(["/bin/sh", "-c", script], env={"COMPOSE_PROJECT_NAME": "Mine"},
                            env_extra={"RR_REAL_DOCKER": docker})
        self.assertEqual(r.rc, 0, r.err)
        rcs = dict(ln.split("=", 1) for ln in r.out.splitlines() if ln.startswith("rc"))
        self.assertEqual(rcs, {"rc1": "1", "rc2": "1", "rc3": "1", "rc4": "0", "rc5": "1", "rc6": "1",
                               "rc7": "0", "rc8": "1", "rc9": "1", "rc10": "1", "rc11": "1", "rc12": "1",
                               "rc13": "1", "rc13b": "1", "rc14": "0", "rc15": "1", "rc16": "1", "rc17": "1", "rc18": "1",
                               "rc19": "143"}, r.err)
        proj = re.search(r"proj=(rr[0-9a-f]{12}-default)\n", r.out).group(1)   # the job's "Mine" dropped
        log = self.calls()
        calls = [c for c in log if " inspect " not in c and not c.startswith(("docker ps", "COMPOSE="))
                 and " ls " not in c]
        lab = re.search(r"rdocker\.rrun=[0-9a-f]{32}", "\n".join(log)).group(0)
        # only full ids of its own objects ever reach docker
        self.assertIn("docker rm -f " + ID_MINE, calls)
        self.assertEqual([c for c in calls if ID_MINE in c], ["docker rm -f " + ID_MINE, "docker stop " + ID_MINE])
        for never in ("other", ID_OTHER, ID_V, "gone", "flaky", "abc123", "shortid", "victim", "-p", "project-name"):
            self.assertFalse([c for c in calls if c.startswith("docker ") and never in c], (never, calls))   # temp paths are random
        self.assertIn("docker rm", calls)                         # no targets at all: docker's own usage error
        self.assertIn('"docker rm" requires at least 1 argument.', r.err)
        self.assertNotIn("docker container prune -f", calls)
        self.assertIn("docker container prune -f --filter label=%s" % lab, calls)
        self.assertFalse([c for c in calls if "system prune" in c])
        # compose: not available in pool jobs at all (argv checks were dodgeable: -p=, --workdir, -vpX)
        self.assertFalse([c for c in calls if c.startswith("docker compose")], calls)
        self.assertEqual([c for c in log if c.startswith("COMPOSE=")], [])
        self.assertEqual(r.err.count("rrun: docker compose is not available in rrun pool jobs"), 6)
        self.assertIn("docker network create --label %s n1" % lab, calls)
        self.assertIn("docker kill " + ID_CM, calls)              # its compose project's container
        for what in ("container other is not this run's", "could not check container flaky",
                     "could not check container shortid", "a container prune", "a system prune",
                     "volume other is not", "container victim is not", "No such container: gone"):
            self.assertIn(what, r.err)
        self.assertNotIn(".shim-err", "\n".join(os.listdir(self.root)))   # no temp file to plant a link at
        # end of run: full ids of its labelled containers (never an rdocker.keep one, never a short
        # id) and its networks; no compose listing, since compose never ran
        rm = [c for c in calls if c.startswith("docker rm -f -v ")]
        self.assertEqual(rm, ["docker rm -f -v %s" % ID_C1], calls)
        self.assertIn("docker network rm " + net, calls)
        self.assertFalse([l for l in log if "--filter label=com.docker.compose.project=" in l], log)

    def test_runs_log_v2_fields_and_every_parser_still_reads_it(self):
        p, rid, st, ts = self.start(["/bin/sh", "-c", "exit 0"], job_cls="heavy", waited_s=2.5,
                                    owner={"id": "session:abc-1", "name": "w", "client": "c"})
        self.assertEqual(p.wait(30), 0)
        self.until(lambda: self.runs_log() and rid in self.runs_log()[-1], 10, "the run log")
        line = self.runs_log()[-1]
        self.assertRegex(line, r"^\S+ repo=\S+ wt=\S+ sha=\S+ outcome=rc=0 prepare_s=\S+ cmd_s=\S+ "
                               r"argv=/bin/sh -c exit 0\trun=%s owner=session:abc-1 cls=heavy "
                               r"wait_s=(\d+\.\d) exit_reason=pass setup=(warm|cold) pred_s=- client=- pv=- node=20 lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$" % rid)
        self.assertGreaterEqual(float(re.search(r"wait_s=(\S+)", line).group(1)), 2.5)
        # rd_pool's probe (perl, as on a worker): the command's evidence without the v2 fields
        import rd_pool
        req = {"slug": SLUG, "sig": "/bin/sh -c exit 0", "kind": "other", "kinds": [list(k) for k in rd_pool.KINDS]}
        pr = subprocess.run(["/usr/bin/perl", "-e", rd_pool.PROBE], input=json.dumps(req).encode(),
                            capture_output=True, env=self.env(), timeout=30)
        ev = json.loads(pr.stdout.decode().strip().splitlines()[-1])["ev"]
        self.assertEqual(len(ev["sig"]), 1)
        self.assertEqual(ev["rows"][-1][0], "pass")
        # the dashboard reporter's own parseRunsLog (node; the reporter itself is not changed)
        node = shutil.which("node")
        if node:
            js = ("import {parseRunsLog} from %s; import fs from 'fs';"
                  "process.stdout.write(JSON.stringify(parseRunsLog(fs.readFileSync(0, 'utf8'))))"
                  % json.dumps("file://" + os.path.join(rdmods.STAGE, "reporter", "rd-reporter.mjs")))
            rr = subprocess.run([node, "--input-type=module", "-e", js], input=(line + "\n").encode(),
                                capture_output=True, timeout=60,
                                env=rdmods.child_env(self.home, os.path.dirname(node)))
            self.assertEqual(rr.returncode, 0, rr.stderr)
            runs = json.loads(rr.stdout)
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["outcome"], "rc=0")
            self.assertTrue(runs[0]["argv"].startswith("/bin/sh -c exit 0"), runs[0])

    def test_runs_log_node_is_the_major_the_run_used_else_dash(self):
        """node= is `node -v` on the run's own PATH (the fake node: v20), `-` when it cannot be known:
        node missing / unparseable, or the run never took a slot."""
        r = self.run_runner(["/bin/sh", "-c", "node -v"])
        self.assertEqual((r.rc, r.out), (0, "v20.0.0\n"), r.err)
        self.assertRegex(self.runs_log()[-1], r"\trun=.* pv=- node=20 lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$")
        wfile(os.path.join(self.bin, "node"), "#!/bin/sh\necho not-a-version\n")
        r = self.run_runner(["/bin/sh", "-c", "exit 0"])
        self.assertEqual(r.rc, 0, r.err)
        self.assertRegex(self.runs_log()[-1], r"exit_reason=pass .* node=- lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$")
        r = self.run_runner(["/bin/sh", "-c", "exit 0"], cls="BAD")         # refused before any slot
        self.assertEqual(r.rc, 65, r.err)
        self.assertRegex(self.runs_log()[-1], r"exit_reason=refused .* node=- lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=- guess=\S+$")

    def test_runs_log_placed_is_the_clients_placement_else_dash(self):
        """placed= is the header's placement (forced: rrun --host / RRUN_HOST; routed: the pool chose), `-`
        from a client that sends none; any other value is refused before a slot, like a bad cls."""
        for want in ("forced", "routed"):
            r = self.run_runner(["/bin/sh", "-c", "exit 0"], placed=want)
            self.assertEqual(r.rc, 0, r.err)
            self.assertRegex(self.runs_log()[-1], r"exit_reason=pass .* wgate=\S+ placed=%s guess=\S+$" % want)
        r = self.run_runner(["/bin/sh", "-c", "exit 0"])                    # an older client: no field
        self.assertEqual(r.rc, 0, r.err)
        self.assertRegex(self.runs_log()[-1], r"exit_reason=pass .* wgate=\S+ placed=- guess=\S+$")
        for bad in ("pinned", "forced routed", ["forced"]):
            r = self.run_runner(["/bin/sh", "-c", "echo ran"], placed=bad)
            self.assertEqual((r.rc, r.out), (65, ""), r.err)
            self.assertIn("bad placed", r.err)
            self.assertRegex(self.runs_log()[-1], r"exit_reason=refused .* placed=- guess=-$")   # never the raw value
        r = self.run_runner(["/bin/sh", "-c", "echo ran"], placed=None)    # JSON null: refused too
        self.assertEqual(r.rc, 65, r.err)
        # refused by an earlier check (the sha): the later header fields were never validated, and none of
        # them reaches the row raw - one line, `-` in their place
        n = len(self.runs_log())
        r = self.run_runner(["/bin/sh", "-c", "echo ran"], sha="bad", placed="forced\nx", job_cls="a b",
                            client="zz z", pred_s="1\t2", spred_s="3 4", guess="5/6 7", pool_version="5\n")
        self.assertEqual((r.rc, r.out), (65, ""), r.err)
        rows = self.runs_log()[n:]
        self.assertEqual(len(rows), 1, rows)
        self.assertRegex(rows[0], r"exit_reason=refused setup=- pred_s=- client=- pv=- .* spred_s=- .* placed=- guess=-$")
        self.assertIn(" cls=- ", rows[0])

    def hung_node(self):
        """A fake node that hangs with descendants: its own pid and two children's go to files."""
        pids = [os.path.join(self.d, "node.%s" % n) for n in ("pid", "kid1", "kid2")]
        wfile(os.path.join(self.bin, "node"), "#!/bin/sh\necho $$ > '%s'\nsleep 60 & echo $! > '%s'\n"
              "sleep 60 & echo $! > '%s'\nwait\n" % tuple(pids))
        return pids

    def assert_all_gone(self, pidfiles):
        pids = []
        for f in pidfiles:
            self.until(lambda: os.path.exists(f) and open(f).read().strip(), 5, f)
            with open(f) as fh:
                pids.append(int(fh.read()))

        def gone():
            for pid in pids:
                try:
                    os.kill(pid, 0)
                    return False
                except ProcessLookupError:
                    pass
            return True
        self.until(gone, 10, "the node probe and its descendants to be gone")

    def test_a_hung_node_is_bounded_killed_and_the_job_still_runs(self):
        """`node -v` runs while the slot is held, before supervision: past RR_NODE_V_S its whole group
        (descendants too) is killed and reaped, node is unknown (`node=-`), and the job runs as usual."""
        pids = self.hung_node()
        t0 = time.monotonic()
        r = self.run_runner(["/bin/sh", "-c", "echo ran"], env_extra={"RR_NODE_V_S": "1"})
        self.assertEqual((r.rc, r.out), (0, "ran\n"), r.err)
        self.assertLess(time.monotonic() - t0, 30)
        self.assertRegex(self.runs_log()[-1], r"exit_reason=pass .* node=- lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$")
        self.assert_all_gone(pids)

    def test_a_signal_during_the_node_probe_leaves_nothing_behind(self):
        pids = self.hung_node()

        def term(p):
            self.until(lambda: all(os.path.exists(f) for f in pids), 20, "the node probe")
            p.send_signal(signal.SIGTERM)
        r = self.run_runner(["/bin/sh", "-c", "echo ran"], env_extra={"RR_NODE_V_S": "120"}, action=term)
        self.assertEqual(r.rc, 128 + signal.SIGTERM, r.err)
        self.assertEqual(r.out, "")                                       # the job never started
        self.assert_all_gone(pids)

    def test_no_node_at_all_still_runs_and_logs_unknown(self):
        os.unlink(os.path.join(self.bin, "node"))
        if shutil.which("node", path=rdmods.safe_path()):
            self.skipTest("a node on the system PATH")
        r = self.run_runner(["/bin/sh", "-c", "echo ran"])
        self.assertEqual((r.rc, r.out), (0, "ran\n"), r.err)
        self.assertRegex(self.runs_log()[-1], r"exit_reason=pass .* node=- lock_s=\S+ slot_s=[\d.]+ spred_s=\S+ cpu_s=\S+ away_s=\S+ peak_mb=\S+ wgate=\S+ placed=\S+ guess=\S+$")

    def test_norun_only_from_the_runners_signed_record_else_gone(self):
        # no record of the run at all (never here, or its spool was swept): it may have run -> GONE
        self.nonce = uuid.uuid4().hex
        r = self.attach(str(uuid.uuid4()))
        self.assertEqual(r.rc, 70, r.err)
        self.assertIn(self.nonce + " GONE no record of this run here", r.err)
        self.assertNotIn("NORUN", r.err)
        # a .norun the command could have planted (no valid signature) proves nothing
        rid = str(uuid.uuid4())
        os.makedirs(os.path.join(self.root, "spool"), exist_ok=True)
        wfile(self.sp(rid, "norun"), "norun mac=%s\n" % ("0" * 64))
        self.assertIn(" GONE ", self.attach(rid).err)
        # a run that finished and whose spool was then deleted: GONE, never NORUN
        p, rid, st, ts = self.start(["/bin/sh", "-c", "exit 0"])
        self.assertEqual(p.wait(30), 0)
        self.until(lambda: not os.path.exists(self.sp(rid, "lock")) or not self.keeper_holds(rid), 20, "the end")
        for n in os.listdir(os.path.join(self.root, "spool")):
            if n.startswith(rid):
                os.unlink(os.path.join(self.root, "spool", n))
        r = self.attach(rid)
        self.assertIn(" GONE ", r.err)
        self.assertNotIn("NORUN", r.err)

    def keeper_holds(self, rid):
        try:
            with open(self.sp(rid, "lock")) as f:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return False
        except OSError:
            return True

    def test_a_kept_mirror_waits_for_its_detached_run_then_busy(self):
        """A lost link: the keeper still runs in the worktree's mirror; the client's next run of the
        same worktree must not check out under it - it waits (its slot-wait budget), then 73."""
        pidf, go2 = os.path.join(self.d, "pid"), os.path.join(self.d, "go2")
        p, rid, st, ts = self.start(["/bin/sh", "-c", "echo $$ > %s; while [ ! -e %s ]; do sleep 0.05; done"
                                     % (pidf, go2)], slots=2)
        self.wait_for(pidf)
        p.kill()
        p.wait()
        t0 = time.time()
        r = self.run_runner(["true"], slots=2, wait_min=0.03)          # ~2 s budget
        self.assertEqual(r.rc, 73, r.err)
        self.assertIn("an earlier run of this worktree still runs here", r.err)
        self.assertGreater(time.time() - t0, 1.5)
        open(go2, "w").close()                                          # the detached run ends
        self.until(lambda: not self.keeper_holds(rid), 20, "the keeper's end")
        self.assertEqual(self.run_runner(["true"], slots=2).rc, 0)       # the mirror is free again

for _n in [n for n in vars(RunnerTest) if n.startswith("test")]:
    setattr(DetachedRuns, _n, None)    # it reuses RunnerTest's fixture, not its tests


if __name__ == "__main__":
    unittest.main()
