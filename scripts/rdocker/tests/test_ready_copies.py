"""rr_runner.pl's ready copies: node_modules clones made ahead of time by a background helper, claimed by a run
with one rename, and the replaced node_modules deleted by that same helper."""
import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import unittest
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
import test_runner as tr  # noqa: E402
from test_runner import SLUG, wfile  # noqa: E402

READY = "shared store (no npm ci), a ready copy"
CLONED = "shared store (no npm ci)\n"
POST = ("mkdir -p ../packages/core/dist && cp ../packages/core/src/index.js ../packages/core/dist/index.js"
        " && { test -d node_modules/ro || { mkdir -p node_modules/pkg node_modules/ro && echo a > node_modules/pkg/a.js"
        " && ln -s a.js node_modules/pkg/l && echo r > node_modules/ro/f && chmod 555 node_modules/ro; }; }")
# RR_CP: the host's own cp whatever flags the runner chose; a helper's copy (into .junk-*) logs itself and waits
# while the file "slow" is there
CP = r"""#!/bin/sh
for a; do src=$dst; dst=$a; done
case "$dst" in *"/.junk-"*)
  echo "$$ $PPID" >> '%(d)s/copies'
  while [ -e '%(d)s/slow' ]; do sleep 0.1; done ;;
esac
[ -e '%(d)s/cp-fails' ] && exit 1
[ -e '%(d)s/cp-switches-off' ] && echo off > '%(d)s/share'
%(cp)s "$src" "$dst"
"""
# "free" holds a percent; "claims" is a run that takes every ready copy just before the helper looks again; "late"
# is a run that leaves junk after the helper's last look under its lock (its second look that finds no work)
DF = """#!/bin/sh
[ -e '%(d)s/claims' ] && for r in "$2"/.ready-*; do mv "$r" '%(d)s/claimed.'$$; done 2>/dev/null
if [ -e '%(d)s/late' ] && [ -d "$(echo "$2"/.ready-*)" ] && [ ! -d "$(echo "$2"/.junk-*)" ]; then
  echo look >> '%(d)s/late'
  [ "$(wc -l < '%(d)s/late')" -eq 2 ] && mkdir "$2/.junk-99999999999999999999999999999999"
fi
echo head
echo "fs 100000000 0 $(cat '%(d)s/free')000000 0%% /"
"""


def tree(top):
    out = {}
    for d, dirs, files in os.walk(top):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            body = os.readlink(p) if os.path.islink(p) else open(p).read() if n in files else None
            out[os.path.relpath(p, top)] = (st.st_mode, body)
    return out


def ino(path):
    return os.lstat(path).st_ino


class ReadyCopies(unittest.TestCase):
    run_runner, git, calls, header = (tr.RunnerTest.run_runner, tr.RunnerTest.git, tr.RunnerTest.calls,
                                      tr.RunnerTest.header)
    commit, runs_log = tr.RunnerTest.commit, tr.RunnerTest.runs_log
    HOST = {}

    def setUp(self):
        tr.RunnerTest.setUp(self)
        self.store = os.path.join(self.root, "deps")
        self.slow = os.path.join(self.d, "slow")
        cp = "/bin/cp -cR" if sys.platform == "darwin" else "/bin/cp -a --reflink=auto"
        for name, text in (("fake-cp", CP % {"d": self.d, "cp": cp}), ("fake-df", DF % {"d": self.d})):
            wfile(os.path.join(self.d, name), text)
            os.chmod(os.path.join(self.d, name), 0o755)
        self.free(90)
        self.commit({".gitignore": "node_modules\n.env*\ndist/\n",
                     "packages/core/package.json": json.dumps({"name": "core"}),
                     "packages/core/src/index.js": "v1",
                     "server/package.json": json.dumps({"dependencies": {"core": "file:../packages/core"},
                                                        "scripts": {"postinstall": POST}}),
                     "server/package-lock.json": "{}"})

    def tearDown(self):
        for p in (self.slow, os.path.join(self.d, "claims")):
            if os.path.exists(p):
                os.unlink(p)
        self.until(self.helper_gone)
        for d, dirs, _ in os.walk(self.d):
            for n in dirs:
                if not os.path.islink(os.path.join(d, n)):
                    os.chmod(os.path.join(d, n), 0o700)
        shutil.rmtree(self.d)

    def env(self, **extra):
        kw = dict(RR_CP=os.path.join(self.d, "fake-cp"), RR_DF_CMD=os.path.join(self.d, "fake-df"),
                  RR_SHARE_FILE=os.path.join(self.d, "share"))
        return tr.RunnerTest.env(self, **{**kw, **self.HOST, **extra})

    # ---------------------------------------------------------------- helpers
    def free(self, pct):
        wfile(os.path.join(self.d, "free"), str(pct))

    def until(self, cond, secs=20):
        end = time.time() + secs
        while not cond():
            self.assertLess(time.time(), end, "timed out; store: %s" % (os.path.isdir(self.store) and os.listdir(self.store)))
            time.sleep(0.05)

    def named(self, prefix):
        return sorted(e for e in os.listdir(self.store) if e.startswith(prefix))

    def ready(self):
        return [e for e in self.named(".ready-") if os.path.isdir(os.path.join(self.store, e, "node_modules"))]

    def helper_gone(self):    # its lock is free before its last look, so its process counts too
        if any(self.alive(h) for _, h in self.copies()):
            return False
        lock = os.path.join(self.root, "state", "ready.lock")
        if not os.path.exists(lock):
            return True
        with open(lock) as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        return True

    def copies(self):
        """(pid of the copy, pid of its helper) for every copy a helper started."""
        p = os.path.join(self.d, "copies")
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [tuple(map(int, ln.split())) for ln in f]

    def alive(self, pid):
        return tr.RunnerTest.alive(self, pid)

    def nm(self, wt):
        return os.path.join(self.root, "w2", "%s-%s" % (SLUG, wt), "server", "node_modules")

    def run_in(self, wt, **kw):
        r = self.run_runner(["cat", "../packages/core/dist/index.js"], wt12=wt, relcwd="server",
                            stamps={"dirs": ["server"]}, env={"FAKE_RUN_SCRIPTS": "1"}, **kw)
        self.assertEqual((r.rc, r.out), (0, "v1"), r.err)
        return r

    def stocked(self):
        """A store with one entry and its ready copy -> (entry's node_modules, ready copy's node_modules)."""
        self.run_in("a" * 12)
        self.until(lambda: self.ready() and self.helper_gone())
        (entry,) = [e for e in os.listdir(self.store) if re.fullmatch("[0-9a-f]{32}", e)]
        self.assertEqual(self.ready(), [".ready-" + entry])
        return tuple(os.path.join(self.store, e, "node_modules") for e in (entry, ".ready-" + entry))

    # ------------------------------------------------------------------ claim
    def test_a_claim_gives_the_same_tree_as_a_clone_and_runs_the_same_scripts(self):
        entry, ready = self.stocked()
        before, first = tree(entry), ino(ready)
        posts = lambda: self.calls().count("npm run postinstall")                       # noqa: E731
        n = posts()
        r = self.run_in("b" * 12)
        self.assertIn(READY, r.err)
        self.assertEqual(ino(self.nm("b" * 12)), first)
        self.assertEqual(posts(), n + 1)
        self.assertIn(" setup=spare ", self.runs_log()[-1])
        self.until(lambda: self.ready() and self.helper_gone())
        os.rename(os.path.dirname(ready), os.path.join(self.d, "hidden"))
        r = self.run_in("c" * 12)
        self.assertIn(CLONED, r.err)
        self.assertEqual(posts(), n + 2)
        self.assertEqual(tree(self.nm("b" * 12)), tree(self.nm("c" * 12)))
        self.assertEqual(tree(entry), before)

    def test_two_runs_at_once_never_share_a_copy(self):
        self.stocked()
        wts, out = ["b" * 12, "c" * 12, "d" * 12], {}
        ts = [threading.Thread(target=lambda w=w: out.__setitem__(w, self.run_in(w, slots=3))) for w in wts]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(out), 3)
        self.assertEqual(len({ino(self.nm(w)) for w in wts}), 3)
        self.assertTrue(any(READY in r.err for r in out.values()))

    def test_a_wrong_partial_or_linked_copy_is_not_used(self):
        entry, ready = self.stocked()
        wfile(os.path.join(ready, ".rr-deps-stamp"), "other")
        wfile(self.slow, "")                                            # no refill meanwhile
        self.assertIn(CLONED, self.run_in("b" * 12).err)
        self.assertEqual(self.ready(), [])
        self.until(lambda: self.named(".junk-"))
        half = os.path.join(self.store, self.named(".junk-")[0], "node_modules")
        shutil.copytree(entry, half, symlinks=True)                     # stamped, not published
        self.assertIn(CLONED, self.run_in("c" * 12).err)
        elsewhere = os.path.join(self.d, "elsewhere")
        shutil.copytree(entry, os.path.join(elsewhere, "node_modules"), symlinks=True)
        if os.path.isdir(os.path.dirname(ready)):
            os.rmdir(os.path.dirname(ready))
        os.symlink(elsewhere, os.path.dirname(ready))
        self.assertIn(CLONED, self.run_in("d" * 12).err)
        self.assertEqual(tree(os.path.join(elsewhere, "node_modules")), tree(entry))

    def test_a_failing_copy_command_ends_in_a_normal_install(self):
        _, ready = self.stocked()
        shutil.rmtree(os.path.dirname(ready), True)
        wfile(os.path.join(self.d, "cp-fails"), "")
        r = self.run_in("b" * 12)
        self.assertNotIn("shared store", r.err)
        self.until(lambda: self.helper_gone() and not self.named(".junk-"))
        self.assertEqual(self.ready(), [])

    # ----------------------------------------------------------------- helper
    def test_the_helper_is_single_detached_and_holds_nothing_of_the_run(self):
        self.stocked()
        n = len(self.copies())
        wfile(self.slow, "")
        for wt in ("b" * 12, "c" * 12):       # run_runner returns only once stdout and stderr are closed
            self.run_in(wt, run_id=str(uuid.uuid4()))
        self.until(lambda: len(self.copies()) > n)
        time.sleep(0.5)
        self.assertEqual(len(self.copies()), n + 1)
        copy, helper = self.copies()[-1]
        self.assertTrue(self.alive(copy))
        self.assertEqual(os.getsid(helper) != os.getsid(0), True)
        with open(os.path.join(self.root, "slots", "0")) as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        ps = subprocess.run(["ps", "-o", "nice=,ppid=,args=", "-p", str(helper)], capture_output=True, text=True).stdout
        self.assertRegex(ps, r"^\s*(19|20)\s+1\s+rrun-runner ready-copies")
        os.unlink(self.slow)
        self.until(lambda: self.ready() and not self.alive(helper))

    def test_the_next_copy_is_made_while_the_command_still_runs(self):
        self.stocked()
        r = self.run_runner(["/bin/sh", "-c", "for i in $(seq 100); do [ -d %s/.ready-*/node_modules ] && exit 0; "
                             "sleep 0.1; done; exit 9" % self.store], wt12="b" * 12, relcwd="server",
                            stamps={"dirs": ["server"]}, env={"FAKE_RUN_SCRIPTS": "1"})
        self.assertEqual(r.rc, 0, r.err)

    def test_a_copy_taken_while_the_helper_works_is_made_again(self):
        self.stocked()
        for wt in ("b" * 12, "c" * 12, "d" * 12):
            self.run_in(wt)
        self.until(lambda: self.ready() and self.helper_gone())

    def test_leftovers_of_a_killed_helper_are_cleaned(self):
        self.stocked()
        n = len(self.copies())
        wfile(self.slow, "")
        self.run_in("b" * 12)
        self.until(lambda: len(self.copies()) > n)
        copy, helper = self.copies()[-1]
        os.kill(helper, signal.SIGKILL)
        os.kill(copy, signal.SIGKILL)
        os.unlink(self.slow)
        self.assertTrue(self.named(".junk-"))
        self.assertEqual(self.ready(), [])
        self.run_in("c" * 12)
        self.until(lambda: self.ready() and self.helper_gone() and not self.named(".junk-"))

    def test_the_replaced_node_modules_goes_even_with_a_read_only_dir_inside(self):
        self.stocked()
        old = self.nm("a" * 12)
        self.assertEqual(os.stat(os.path.join(old, "ro")).st_mode & 0o777, 0o555)
        os.unlink(os.path.join(old, ".rr-deps-stamp"))
        was = ino(old)
        shared = os.path.join(self.d, "shared")                         # a file in it that is used elsewhere too
        os.chmod(os.path.join(old, "ro", "f"), 0o444)
        os.link(os.path.join(old, "ro", "f"), shared)
        wfile(self.slow, "")
        self.assertIn(READY, self.run_in("a" * 12).err)
        self.assertNotEqual(ino(old), was)
        os.unlink(self.slow)
        self.until(lambda: not [e for e in self.named(".junk-") if ino(os.path.join(self.store, e)) == was])
        self.assertEqual(os.stat(shared).st_mode & 0o777, 0o444)

    def set_up_again(self, wt):
        was = ino(self.nm(wt))
        os.unlink(os.path.join(self.nm(wt), ".rr-deps-stamp"))
        r = self.run_in(wt)
        self.assertIn("(no npm ci)", r.err)
        self.assertNotEqual(ino(self.nm(wt)), was)
        return r

    def test_a_tree_that_cannot_be_deleted_here_is_moved_out_of_the_way(self):
        self.stocked()
        with open(os.path.join(self.root, "state", "ready.lock")) as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            for i in range(8):
                os.mkdir(os.path.join(self.store, ".junk-" + ("%x" % i) * 32))
            shut = os.path.join(self.nm("a" * 12), "shut")
            os.mkdir(shut)
            wfile(os.path.join(shut, "f"), "")
            os.chmod(shut, 0)
            self.set_up_again("a" * 12)
        self.run_in("b" * 12)
        self.until(lambda: self.helper_gone() and not self.named(".junk-"))

    def test_nothing_is_left_for_a_helper_that_will_not_come(self):
        _, ready = self.stocked()
        with open(os.path.join(self.root, "state", "ready.lock")) as f:
            fcntl.flock(f, fcntl.LOCK_EX)                               # no helper works from here on
            for i in range(7):
                os.mkdir(os.path.join(self.store, ".junk-" + ("%x" % i) * 32))
            self.set_up_again("a" * 12)
            self.assertEqual(len(self.named(".junk-")), 8)
            self.set_up_again("a" * 12)
            self.assertEqual(len(self.named(".junk-")), 8)
            for e in self.named(".junk-"):
                subprocess.run("chmod -R u+rwx {0}; rm -rf {0}".format(os.path.join(self.store, e)), shell=True, check=True)
            self.free(5)
            self.set_up_again("a" * 12)
            self.assertEqual(self.named(".junk-"), [])
            self.free(90)
            wfile(os.path.join(self.d, "cp-switches-off"), "")          # sharing goes off during the set-up
            self.set_up_again("a" * 12)
            self.assertEqual(self.named(".junk-"), [])

    def test_the_next_copy_is_made_before_the_junk_is_deleted(self):
        self.stocked()
        n = len(self.copies())
        junk = os.path.join(self.store, ".junk-" + "1" * 32)
        os.mkdir(junk)
        wfile(self.slow, "")
        self.run_in("b" * 12)
        self.until(lambda: len(self.copies()) > n)
        self.assertTrue(os.path.isdir(junk))
        os.unlink(self.slow)
        self.until(lambda: self.ready() and self.helper_gone() and not self.named(".junk-"))

    def test_junk_left_just_as_the_helper_lets_go_of_its_lock_is_deleted(self):
        self.stocked()
        late = os.path.join(self.d, "late")
        wfile(late, "")
        self.run_in("b" * 12)
        self.until(lambda: open(late).read().count("look") >= 2 and self.helper_gone())
        time.sleep(0.5)
        self.until(self.helper_gone)
        self.assertEqual(self.named(".junk-"), [])

    def test_one_helper_makes_at_most_six_copies(self):
        self.stocked()
        n = len(self.copies())
        self.run_in("b" * 12)
        wfile(os.path.join(self.d, "claims"), "")
        self.until(lambda: len(self.copies()) > n and self.helper_gone())
        self.run_in("c" * 12)
        time.sleep(0.5)
        self.until(self.helper_gone)
        made = [h for _, h in self.copies()[n:]]
        self.assertEqual(max(made.count(h) for h in made), 6)

    # ------------------------------------------------------------------ limits
    def test_no_copies_are_made_or_kept_when_the_disk_is_low(self):
        self.stocked()
        self.free(5)
        self.run_in("b" * 12)
        self.run_in("c" * 12)
        self.until(self.helper_gone)
        self.assertEqual(self.ready(), [])
        self.free(90)
        self.run_in("d" * 12)
        self.until(lambda: self.ready() and self.helper_gone())
        for e in ("1" * 32, ".ready-" + "1" * 32):                      # another entry's, which no run claims
            os.makedirs(os.path.join(self.store, e, "node_modules"))
        self.free(5)
        wfile(os.path.join(self.nm("d" * 12), ".rr-deps-stamp"), "old")
        self.run_in("d" * 12)
        self.until(lambda: self.helper_gone() and not self.ready() and not self.named(".junk-"))

    def test_the_owner_stops_a_copy_in_progress(self):
        def switch_off(_):
            wfile(os.path.join(self.d, "share"), "off\n")

        def stop_jobs(helper):
            os.kill(helper, signal.SIGUSR1)
        self.stocked()
        for wt, stop in (("b" * 12, stop_jobs), ("c" * 12, switch_off)):
            wfile(self.slow, "")
            n = len(self.copies())
            self.run_in(wt)
            self.until(lambda: len(self.copies()) > n)
            copy, helper = self.copies()[-1]
            stop(helper)
            self.until(lambda: not self.alive(helper) and not self.alive(copy))
            self.assertEqual(self.ready(), [])
            os.unlink(self.slow)

    def test_only_recent_entries_and_at_most_six(self):
        entry, _ = self.stocked()
        now = time.time()
        for i, age in enumerate((10, 20, 30, 40, 50, 60, 4000)):
            p = os.path.join(self.store, ("%x" % i) * 32)
            os.makedirs(os.path.join(p, "node_modules"))
            os.utime(p, (now - age, now - age))
        os.makedirs(os.path.join(self.store, ".ready-" + "6" * 32, "node_modules"))
        self.run_in("b" * 12)
        key = os.path.basename(os.path.dirname(entry))
        want = sorted(".ready-" + k for k in (key, *(c * 32 for c in "01234")))
        self.until(lambda: self.ready() == want and self.helper_gone())


    def test_a_worker_told_to_keep_more_spares_keeps_older_ones_too(self):
        entry, _ = self.stocked()
        now = time.time()
        for i, age in enumerate((10, 20, 30, 40, 50, 60, 4000, 3 * 86400)):
            p = os.path.join(self.store, ("%x" % i) * 32)
            os.makedirs(os.path.join(p, "node_modules"))
            os.utime(p, (now - age, now - age))
        self.run_in("b" * 12, spares=40)
        key = os.path.basename(os.path.dirname(entry))
        want = sorted(".ready-" + k for k in (key, *(c * 32 for c in "0123456")))
        self.until(lambda: self.ready() == want and self.helper_gone())

    def test_the_run_log_tells_a_spare_from_a_copy(self):
        self.stocked()
        self.run_in("b" * 12)
        self.assertIn("setup=spare", self.runs_log()[-1])


class ReadyCopiesLinux(ReadyCopies):
    """The same behaviour with the runner's Linux branches (its flags are checked by test_runner)."""
    HOST = {"RR_OS": "linux"}


class DiskLimits(unittest.TestCase):
    def test_the_helper_and_the_prune_agree_on_a_low_disk(self):
        with open(tr.RUNNER) as f:
            runner = re.search(r"DISK_LOW => \{ darwin => \[(\d+), (\d+)\], linux => \[(\d+), (\d+)\] \}", f.read())
        with open(os.path.join(rdmods.STAGE, "server", "rd-tune.sh")) as f:
            text = f.read()
        tune = [re.findall(r"PRUNE_MIN_FREE_%s:-(\d+)" % u, text) for u in ("PCT", "GB")]
        self.assertEqual(runner.groups(), (tune[0][0], tune[1][0], tune[0][1], tune[1][1]))


if __name__ == "__main__":
    unittest.main()
