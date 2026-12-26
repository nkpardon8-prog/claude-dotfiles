"""server/rd-rrfs.sh: the reflink ~/rr volume. Sizing, the copy rules (store dedupe made exact by checksum,
store-covered mirror node_modules left out, reinstalled ones recopied), the idle-only cutover under the slot
locks, rollback and drop-old - all against temp dirs, with a fake loop volume (mount/umount move one
directory in and out of place) and fake findmnt/mountpoint/losetup/mkfs.xfs. Never touches a real ~/rr."""
import fcntl
import hashlib
import os
import pwd
import shutil
import subprocess
import tempfile
import unittest

import rdmods
from rdmods import STAGE

RRFS = os.path.join(STAGE, "server", "rd-rrfs.sh")
PROV = os.path.join(STAGE, "server", "provision-linux.sh")
NPM_MTIME = 499162500   # 1985-10-26T08:15:00Z: npm's fixed mtime for every package file

# The fake volumes: $FS/vol<key> is an image's content while unmounted (<key> = its path, / and . as _); mount
# moves it onto the (empty) dir and umount moves it back. A tmpfs mount is a plain dir whose content an unmount
# loses; a bind mount is a symlink. $FS/mounted lists what is mounted.
KEY = 'k() { printf "%s" "$1" | tr "/." "__"; }\n'
FAKES = {
    "mountpoint": '[ "$1" = -q ] && shift; grep -qxF -- "$1" "$FS/mounted" 2>/dev/null\n',
    "findmnt": (KEY + 'for a; do p=$a; done\ncase " $* " in *" SOURCE "*) cat "$FS/src$(k "$p")" 2>/dev/null; exit 0 ;;\n'
                '  *" OPTIONS "*) cat "$FS/opts$(k "$p")" 2>/dev/null; exit 0 ;; esac\n'
                'while IFS= read -r m; do case "$p/" in "$m"/*) echo xfs; exit 0 ;; esac; done '
                '< "$FS/mounted" 2>/dev/null\necho ext4\n'),
    "xfs_growfs": 'echo "$*" >> "$FS/growfs.args"\n',
    "losetup": (KEY + 'case "$1" in\n  -c) echo "$2" >> "$FS/resized"; exit 0 ;;\n  -j) cat "$FS/loop$(k "$2")" 2>/dev/null ;;\n'
                '  -d) for f in "$FS"/loop_*; do [ "$(cat "$f")" = "$2" ] && rm -f "$f"; done; exit 0 ;;\n'
                '  *) for a; do i=$a; done; echo "$*" >> "$FS/losetup.args"\n'
                '     echo "/dev/loop$(k "$i")" > "$FS/loop$(k "$i")"; cat "$FS/loop$(k "$i")" ;;\nesac\n'),
    "mount": (KEY + 'd=""; for a; do s=$d; d=$a; done\ncase " $* " in\n'
              '  *" remount,"*) echo "$s" > "$FS/opts$(k "$d")"; exit 0 ;;\n'
              '  *" -t tmpfs "*) mkdir -p "$d"; echo "$d" >> "$FS/mounted"; echo "$d" >> "$FS/tmpfs"; echo "$*" > "$FS/tmpfs.args"\n'
              '    echo "$*" | sed -n "s/.* -o \\([^ ]*\\).*/\\1/p" > "$FS/opts$(k "$d")"; exit 0 ;;\n'
              '  *" --bind "*) [ -f "$FS/fail-bind" ] && exit 32; [ "$d" = . ] && d=$(pwd -P); rmdir "$d" || exit 32; ln -s "$s" "$d"; echo "$d" >> "$FS/mounted"; echo "$d" >> "$FS/binds"; exit 0 ;;\nesac\n'
              'key=${s#/dev/loop}\n[ -d "$FS/vol$key" ] || { echo "fake mount: no volume" >&2; exit 32; }\n'
              'rmdir "$d" || exit 32\nmv "$FS/vol$key" "$d" && echo "$d" >> "$FS/mounted"\n'
              'echo "$key" > "$FS/at$(k "$d")"; echo "$s" > "$FS/src$(k "$d")"; echo "$*" >> "$FS/mount.args"\n'),
    "umount": (KEY + '[ "$1" = -l ] && shift\ngrep -qxF -- "$1" "$FS/mounted" || exit 32\n'
               'grep -qxF -- "$1" "$FS/busy" 2>/dev/null && { echo "umount: $1: target is busy" >&2; exit 32; }\n'
               'if grep -qxF -- "$1" "$FS/binds" 2>/dev/null; then rm "$1" && mkdir "$1"\n'
               'elif grep -qxF -- "$1" "$FS/tmpfs" 2>/dev/null; then rm -rf "$1" && mkdir "$1"\n'
               'else mv "$1" "$FS/vol$(cat "$FS/at$(k "$1")")" && mkdir "$1"; rm -f "$FS/src$(k "$1")"; fi\n'
               'for f in mounted binds tmpfs; do [ -f "$FS/$f" ] || continue; grep -vxF -- "$1" "$FS/$f" > "$FS/m.tmp"; mv "$FS/m.tmp" "$FS/$f"; done\n'),
    "chattr": '[ "$1 $2" = "+i ." ] && [ -f "$FS/chattr-hook" ] && sh "$FS/chattr-hook"\nexit 0\n',   # the hook: a job racing the pin
    "chown": "exit 0\n",                  # everything here is the test user's already
    "blkid": KEY + 'for a; do i=$a; done\n[ -f "$FS/formatted$(k "$i")" ] && echo xfs\n',
    "mkfs.xfs": (KEY + 'for a; do i=$a; done\ntouch "$FS/formatted$(k "$i")"; rm -rf "$FS/vol$(k "$i")"; mkdir -p "$FS/vol$(k "$i")"\n'
                 'echo "$*" > "$FS/mkfs.args"\n'),
    "truncate": 'perl -e \'open my $f, ">>", $ARGV[1] or die; truncate $f, $ARGV[0] =~ /^(\\d+)G$/ ? $1 << 30 : $ARGV[0]\' "$2" "$3"\n',
    "pgrep": 'cat "$FS/pids" 2>/dev/null\n',
}


def key(path):
    return path.replace("/", "_").replace(".", "_")


def tree(root):
    """{relative path: content} of every file under root (symlinks as 'L:<target>')."""
    out = {}
    for d, dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            rel = os.path.relpath(p, root)
            out[rel] = ("L:" + os.readlink(p)) if os.path.islink(p) else open(p, "rb").read()
    return out


def deps_key(slug, rel, stamp):   # rr_runner.pl deps_key
    return hashlib.sha256(("%s\0%s\0%s" % (slug, rel, stamp)).encode()).hexdigest()[:32]


class RrfsBase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="rdk-rrfs-", dir="/tmp"))   # a bind names its dir by pwd -P
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.rr, self.stage, self.fs = (os.path.join(self.tmp, d) for d in ("home/rr", "stage", "fs"))
        self.img = os.path.join(self.tmp, "img", "rr.xfs")
        self.ramdir, self.keep = os.path.join(self.tmp, "ram"), os.path.join(self.tmp, "keep")
        self.ram_img = os.path.join(self.ramdir, "rr.xfs")
        self.mode_file = os.path.join(self.tmp, "etc", "rrfs.mode")
        self.bin = os.path.join(self.tmp, "bin")
        for d in (self.rr, self.fs, self.bin, os.path.dirname(self.img)):
            os.makedirs(d)
        open(os.path.join(self.fs, "mounted"), "w").close()
        for name, body in FAKES.items():
            p = os.path.join(self.bin, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\n" + body)
            os.chmod(p, 0o755)
        self.user = pwd.getpwuid(os.getuid()).pw_name
        with open(os.path.join(self.tmp, "tune.conf"), "w") as f:
            f.write("RD_USER=%s\n" % self.user)
        self.df_avail_gb = 500

    def run_rrfs(self, *args, **extra):
        df = os.path.join(self.bin, "fake-df")
        with open(df, "w") as f:
            f.write("#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted'\n"
                    "echo \"/dev/x 1000000000 1 %d 1%% $1\"\n" % (self.df_avail_gb * 1048576))
        os.chmod(df, 0o755)
        env = rdmods.child_env(self.tmp, self.bin, **{
            "FS": self.fs, "RD_CONF": os.path.join(self.tmp, "tune.conf"), "RD_RRFS_ROOT": self.rr,
            "RD_RRFS_IMG": self.img, "RD_RRFS_STAGE": self.stage, "RD_RRFS_UNIT_DIR": os.path.join(self.tmp, "units"),
            "RD_RRFS_CLONE": "cp -a", "RD_RRFS_OTHER_IMGS": os.path.join(self.tmp, "no-other.img"), "RD_DF_CMD": df,
            "RD_NO_SERVICES": "1", "RD_RRFS_SELF": "/usr/local/bin/rd-rrfs",
            "RD_RRFS_LOCK": os.path.join(self.tmp, "rrfs.lock"), "RD_RRFS_RAMDIR": self.ramdir,
            "RD_RRFS_KEEP": self.keep, "RD_RRFS_MODE_FILE": self.mode_file,
            "RD_MEMINFO": os.path.join(self.tmp, "meminfo"), **extra})
        return subprocess.run(["/bin/bash", RRFS] + list(args), capture_output=True, text=True, env=env, timeout=120)

    def write(self, rel, content, mtime=None, root=None):
        p = os.path.join(root or self.rr, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(content)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        return p

    def store_entry(self, key, name, stamp, files, mtime=None):
        nm = "deps/%s/node_modules" % key
        self.write(nm + "/.package-lock.json", '{\n  "name": "%s",\n  "lockfileVersion": 3\n}\n' % name)
        self.write(nm + "/.rr-deps-stamp", stamp)
        for rel, body in files.items():
            self.write(nm + "/" + rel, body, NPM_MTIME)
        if mtime is not None:
            os.utime(os.path.join(self.rr, "deps", key), (mtime, mtime))

    MIRROR = "w2/app.1234-aaaaaaaaaaaa"

    def mirror_with_store(self):
        m = self.MIRROR
        self.store_entry(deps_key("app.1234", "", "S1"), "app", "S1", {"pkg/index.js": "AAAA"})
        self.write(m + "/src/main.ts", "code\n")
        self.write(m + "/node_modules/.rr-deps-stamp", "S1")
        self.write(m + "/node_modules/.package-lock.json", '{\n  "name": "app",\n  "lockfileVersion": 3\n}\n')
        self.write(m + "/node_modules/pkg/index.js", "AAAA", NPM_MTIME)
        self.write(m + "/node_modules/.prisma/client/index.js", "generated by a run\n")   # not in the store
        self.write(m + "/tools/node_modules/.rr-deps-stamp", "S9")         # no store entry: copied whole
        self.write(m + "/tools/node_modules/t/index.js", "TTTT", NPM_MTIME)
        return m

    def make_image(self):
        r = self.run_rrfs("create", "--gb", "20")
        self.assertEqual(r.returncode, 0, r.stderr)

    def basic_rr(self):
        os.makedirs(os.path.join(self.rr, "slots"))
        for n in ("0", "1", "heavy-0"):
            open(os.path.join(self.rr, "slots", n), "w").close()
        self.write("git/app.1234.git/HEAD", "ref: refs/heads/main\n")
        self.write("log/runs.log", "one\n")
        os.symlink("HEAD", os.path.join(self.rr, "git/app.1234.git/link"))


class Static(unittest.TestCase):
    def test_bash_syntax_and_shellcheck(self):
        subprocess.run(["/bin/bash", "-n", RRFS], check=True)
        sc = shutil.which("shellcheck")
        if sc:
            r = subprocess.run([sc, "-S", "warning", RRFS], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)

    def test_unit_orders_the_mount_before_everything_that_writes_rr(self):
        with open(RRFS) as f:
            src = f.read()
        for want in ("Before=ssh.service sshd.service docker.service rd-tune.service rd-doctor.service "
                     "systemd-user-sessions.service", "ExecStart=$SELF mount", "--direct-io=on",
                     "mkfs.xfs -q -m reflink=1"):
            self.assertIn(want, src)

    def test_provision_installs_and_wires_it(self):
        with open(PROV) as f:
            prov = f.read()
        self.assertIn('put_file /usr/local/bin/rd-rrfs 755 < "$SRC/rd-rrfs.sh"', prov)
        self.assertIn("rd-rrfs create --gb", prov)
        # the volume must be in place before rd-tune / the reporter / resilience start writing ~/rr
        self.assertLess(prov.index("say rr-volume"), prov.index("say rd-tune"))
        # RAM mode: chosen by rd-rrfs ram-auto (tested in RamAuto), only for a box still in disk mode, made
        # only on a fresh ~/rr; --rr-ram is validated
        self.assertIn('--rr-ram) RR_RAM=${2:?}', prov)
        self.assertIn('[[ "$RR_RAM" =~ ^(auto|off|[0-9]+)$ ]]', prov)
        self.assertIn("auto) ram=$(rrfs ram-auto)", prov)
        self.assertIn('rrfs create --ram --gb "$ram"', prov)
        self.assertLess(prov.index('rr_mode=$(rrfs mode)'), prov.index("ram=$(rrfs ram-auto)"))
        # a box already in RAM mode (an earlier run, maybe cut short): the unit is repaired and a live volume
        # must be mounted, or provision says so
        ram_branch = prov[prov.index('if [ "$rr_mode" != disk ]; then'):prov.index("elif [ -n \"$(ls -A")]
        self.assertIn('rrfs create --ram --gb "$rr_gb"', ram_branch)
        self.assertIn('systemctl start rd-rrfs.service && mountpoint -q "$RD_HOME/rr"', ram_branch)
        self.assertIn('mountpoint -q "$RD_HOME/rr/spool"', ram_branch)      # checked, never repaired live here
        self.assertNotRegex(ram_branch, r"&& rrfs mount|^\s*rrfs mount")


class Sizing(RrfsBase):
    def test_max_gb_counts_rr_moving_in_and_other_sparse_images(self):
        other = os.path.join(self.tmp, "docker.img")
        with open(other, "wb") as f:
            f.truncate(10 << 30)                       # 10 GB logical, nothing allocated yet
        du = os.path.join(self.bin, "fake-du")
        with open(du, "w") as f:
            f.write("#!/bin/sh\nprintf '%%d\\t%%s\\n' %d \"$2\"\n" % (30 * 1048576))
        os.chmod(du, 0o755)
        self.df_avail_gb = 40
        r = self.run_rrfs("max-gb", RD_RRFS_OTHER_IMGS=other, RD_DU_CMD=du)
        self.assertEqual(r.stdout.strip(), str(40 + 30 - 10 - 15), r.stderr)   # avail + rr - other - reserve

    def test_create_refuses_an_image_that_could_overfill_the_disk(self):
        self.df_avail_gb = 20
        r = self.run_rrfs("create", "--gb", "50")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("could overfill", r.stderr)
        self.assertFalse(os.path.exists(self.img))

    def test_create_formats_writes_the_unit_and_is_idempotent(self):
        r = self.run_rrfs("create", "--gb", "20")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.path.getsize(self.img), 20 << 30)
        self.assertIn("-m reflink=1", open(os.path.join(self.fs, "mkfs.args")).read())
        unit = open(os.path.join(self.tmp, "units", "rd-rrfs.service")).read()
        self.assertIn("ExecStart=/usr/local/bin/rd-rrfs mount", unit)
        self.assertIn("ConditionPathExists=%s" % self.img, unit)
        r2 = self.run_rrfs("create", "--gb", "20")
        self.assertEqual((r2.returncode, r2.stdout), (0, ""), r2.stderr)

    def test_create_needs_a_size(self):
        self.assertNotEqual(self.run_rrfs("create", "--gb", "x").returncode, 0)


class Copy(RrfsBase):
    def setUp(self):
        super().setUp()
        self.basic_rr()
        self.make_image()

    def test_store_entries_dedupe_on_a_base_but_end_up_exact(self):
        # k1 (newer) is copied first and becomes k2's base; k2's index.js has the same size and npm's fixed
        # mtime but other bytes - only a checksum pass can tell, and k1-only files must not leak into k2
        self.store_entry("k1", "app", "S1", {"pkg/index.js": "AAAA", "only-k1.js": "x"}, mtime=2000000000)
        self.store_entry("k2", "app", "S2", {"pkg/index.js": "BBBB", "only-k2.js": "y"}, mtime=1900000000)
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("store: 2 new of 2 entries", r.stdout)
        for k in ("k1", "k2"):
            self.assertEqual(tree(os.path.join(self.stage, "deps", k)), tree(os.path.join(self.rr, "deps", k)))
        self.assertEqual(tree(os.path.join(self.stage, "git")), tree(os.path.join(self.rr, "git")))
        # a later pass copies only new entries and drops vanished ones
        shutil.rmtree(os.path.join(self.rr, "deps", "k1"))
        self.store_entry("k3", "app", "S3", {"pkg/index.js": "CCCC"})
        r = self.run_rrfs("presync")
        self.assertIn("store: 1 new of 2 entries", r.stdout)
        self.assertEqual(sorted(os.listdir(os.path.join(self.stage, "deps"))), ["k2", "k3"])
        self.assertEqual(tree(os.path.join(self.stage, "deps", "k3")), tree(os.path.join(self.rr, "deps", "k3")))

    def test_mirrors_are_exact_store_covered_node_modules_reflinked_first(self):
        m = self.mirror_with_store()
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mirrors: 1 copied, 1 node_modules reflinked from the store first", r.stdout)
        self.assertEqual(tree(os.path.join(self.stage, m)), tree(os.path.join(self.rr, m)))   # all of it
        # reinstalled between passes: same size, npm's mtime, new stamp -> copied whole again, so exact
        self.write(m + "/tools/node_modules/.rr-deps-stamp", "S10")
        self.write(m + "/tools/node_modules/t/index.js", "UUUU", NPM_MTIME)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertEqual(tree(os.path.join(self.stage, m)), tree(os.path.join(self.rr, m)))
        # a mirror the janitor removed is removed from the stage too
        shutil.rmtree(os.path.join(self.rr, m))
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.stage, m)))

    def test_vanished_files_are_not_a_failure_and_trash_is_never_copied(self):
        self.write(".trash/w-old.1/f.js", "being deleted")
        fake = os.path.join(self.bin, "rsync-vanish")
        with open(fake, "w") as f:      # a real copy, then the exit code of files that vanished meanwhile
            f.write('#!/bin/sh\n/usr/bin/rsync "$@"; rc=$?; [ $rc = 0 ] || exit $rc\n'
                    'echo \'file has vanished: "/x"\' >&2; exit 24\n')
        os.chmod(fake, 0o755)
        r = self.run_rrfs("presync", RD_RRFS_RSYNC=fake)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("has vanished", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.stage, ".trash")))
        self.assertTrue(os.path.exists(os.path.join(self.stage, "git/app.1234.git/HEAD")))

    def test_a_second_copy_refuses_while_one_runs_and_a_dead_lock_is_taken_over(self):
        lock = os.path.join(self.tmp, "rrfs.lock")
        os.makedirs(lock)
        sleeper = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(sleeper.kill)
        with open(os.path.join(lock, "pid"), "w") as f:
            f.write(str(sleeper.pid))
        r = self.run_rrfs("presync")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("busy: another rd-rrfs (pid %d)" % sleeper.pid, r.stderr)
        sleeper.kill()
        sleeper.wait()
        r = self.run_rrfs("presync")                                   # the holder died: taken over
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(lock))                         # released on exit

    def test_copy_stops_when_the_disk_under_the_image_runs_low(self):
        self.store_entry("k1", "app", "S1", {"a.js": "x"})
        self.df_avail_gb = 10                                          # < the 15 GB reserve
        r = self.run_rrfs("presync")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("< 15 GB", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.stage, "deps", "k1")))


class Cutover(RrfsBase):
    def setUp(self):
        super().setUp()
        self.basic_rr()
        self.store_entry("k1", "app", "S1", {"a.js": "x"})
        self.make_image()
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.old = self.rr + ".pre-xfs"

    def test_refuses_while_a_slot_is_held(self):
        with open(os.path.join(self.rr, "slots", "1"), "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("busy: slot 1 is held", r.stderr)
        self.assertFalse(os.path.exists(self.old))

    def test_runners_waiting_for_a_slot_do_not_block(self):
        with open(os.path.join(self.fs, "pids"), "w") as f:
            f.write("4242\n4243\n")
        r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("all slots free; 2 runner(s) waiting for a slot", r.stdout)
        self.assertTrue(os.path.exists(self.old))

    def test_cutover_final_pass_then_rollback_then_drop_old(self):
        before = tree(self.rr)
        self.write("log/after-presync.log", "late\n")                   # the final pass must carry it
        r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("cutover done", r.stdout)
        self.assertIn(self.rr, open(os.path.join(self.fs, "mounted")).read().split())
        self.assertEqual(open(os.path.join(self.rr, "log/after-presync.log")).read(), "late\n")
        self.assertEqual(tree(os.path.join(self.rr, "deps")), tree(os.path.join(self.old, "deps")))
        self.assertTrue(os.path.islink(os.path.join(self.rr, "git/app.1234.git/link")))
        self.assertEqual(tree(self.old), {**before, "log/after-presync.log": b"late\n"})
        st = self.run_rrfs("status").stdout
        self.assertIn("fs=xfs reflink=1", st)
        self.assertIn("staged=0 old=1", st)
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)        # again: a no-op
        # rollback puts the old tree back
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertEqual(open(os.path.join(self.rr, "log/after-presync.log")).read(), "late\n")
        self.assertNotIn(self.rr, open(os.path.join(self.fs, "mounted")).read().split())

    def test_dirs_the_copy_makes_keep_rr_modes(self):
        """deps/ w/ w2/ are made by the script (root on a worker): they must take ~/rr's owner and mode."""
        self.write("w2/app.1234-aaaaaaaaaaaa/src.ts", "x")
        for d in ("deps", "w2"):
            os.chmod(os.path.join(self.rr, d), 0o711)
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        for d in ("deps", "w2"):
            self.assertEqual(os.stat(os.path.join(self.stage, d)).st_mode & 0o7777, 0o711, d)

    def test_a_tree_the_rd_user_cannot_write_rolls_back(self):
        os.makedirs(os.path.join(self.rr, "state"))
        os.chmod(os.path.join(self.rr, "state"), 0o500)                 # copied as it is: unwritable
        self.addCleanup(os.chmod, os.path.join(self.rr, "state"), 0o700)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("cannot write: state", r.stderr)
        self.assertIn("rolling back", r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertNotIn(self.rr, open(os.path.join(self.fs, "mounted")).read().split())
        self.assertEqual(open(os.path.join(self.rr, "log/runs.log")).read(), "one\n")
        os.chmod(os.path.join(self.fs, "vol" + key(self.img), "state"), 0o700)   # let tearDown remove the volume

    def test_restore_nm_puts_back_what_an_older_cutover_left_out(self):
        m = self.mirror_with_store()
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)
        shutil.rmtree(os.path.join(self.rr, m, "node_modules"))          # what rd-rrfs before 2026-11-14 did
        lock = os.path.join(self.rr, "w2", ".app.1234-aaaaaaaaaaaa.lock")
        with open(lock, "w") as fh:                                     # a run holds the mirror: skipped
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.run_rrfs("restore-nm")
        self.assertIn("0 node_modules put back, 1 skipped (mirror in use)", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.rr, m, "node_modules")))
        r = self.run_rrfs("restore-nm")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("1 node_modules put back, 0 skipped", r.stdout)
        self.assertEqual(tree(os.path.join(self.rr, m, "node_modules")), tree(os.path.join(self.old, m, "node_modules")))
        self.assertIn("0 node_modules put back", self.run_rrfs("restore-nm").stdout)   # idempotent

    def test_drop_old_only_once_rr_is_the_volume(self):
        r = self.run_rrfs("drop-old")
        self.assertNotEqual(r.returncode, 0)                           # before cutover: refuses
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)
        r = self.run_rrfs("drop-old")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertTrue(os.path.isdir(os.path.join(self.rr, "deps", "k1")))

    def test_boot_mount_refuses_a_non_empty_rr(self):
        r = self.run_rrfs("mount")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not empty", r.stderr)


GIB_KB = 1048576


class RamBase(RrfsBase):
    def setUp(self):
        super().setUp()
        self.mem_gib(128)

    def mem_gib(self, gib):
        with open(os.path.join(self.tmp, "meminfo"), "w") as f:
            f.write("MemTotal:       %d kB\nMemAvailable:   %d kB\n" % (gib * GIB_KB, gib * GIB_KB // 2))

    def mode(self):
        with open(self.mode_file) as f:
            return dict(line.strip().split("=", 1) for line in f if "=" in line)

    def mounted(self):
        with open(os.path.join(self.fs, "mounted")) as f:
            return f.read().split()

    def reboot(self):
        """Power off: every mount is gone, the tmpfs (and the RAM image in it) with it, no loop device left."""
        for m in reversed(self.mounted()):
            subprocess.run([os.path.join(self.bin, "umount"), m], env={**os.environ, "FS": self.fs}, check=True)
        for f in os.listdir(self.fs):
            if f.startswith("loop") or f.endswith(key(self.ram_img)):
                p = os.path.join(self.fs, f)
                shutil.rmtree(p) if os.path.isdir(p) else os.remove(p)
        self.assertFalse(os.path.exists(self.ram_img))

    def runs_log(self):
        with open(os.path.join(self.rr, "log", "runs.log")) as f:
            return f.read()


class RamSizing(RamBase):
    def test_refused_below_the_ram_floor(self):
        for gib, gb, floor in ((60, "auto", 64), (24, "9", 30)):
            self.mem_gib(gib)
            r = self.run_rrfs("create", "--ram", "--gb", gb)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("at least %d GB of RAM" % floor, r.stderr)
            self.assertFalse(os.path.exists(self.mode_file))
            self.assertEqual(self.mounted(), [])

    def test_a_32_gb_box_takes_an_explicit_size_and_keeps_it_across_a_reboot(self):
        with open(os.path.join(self.tmp, "meminfo"), "w") as f:
            f.write("MemTotal:       32754688 kB\n")                 # dell1
        r = self.run_rrfs("create", "--ram", "--gb", "12")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["gb"], "12")

    def test_a_64_gb_box_passes_the_floor(self):
        """MemTotal of a 64 GB box is a little under 64 GiB (firmware and kernel reservations)."""
        with open(os.path.join(self.tmp, "meminfo"), "w") as f:
            f.write("MemTotal:       65800000 kB\n")
        r = self.run_rrfs("create", "--ram", "--gb", "25")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["gb"], "25")

    def test_refused_above_half_of_the_ram(self):
        r = self.run_rrfs("create", "--ram", "--gb", "65")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("over 50% of RAM: at most 64 GB", r.stderr)
        self.assertFalse(os.path.exists(self.mode_file))
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "64").returncode, 0)

    def test_a_volume_in_use_grows_and_keeps_its_size_across_a_reboot(self):
        with open(os.path.join(self.tmp, "meminfo"), "w") as f:
            f.write("MemTotal:       32754688 kB\n")                 # dell1
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "12").returncode, 0)
        self.assertEqual(self.run_rrfs("mount").returncode, 0)
        self.write("deps/x", "kept")
        for gb, why in (("16", "at most 15 GB"), ("12", "larger than 12"), ("11", "larger than 12")):
            r = self.run_rrfs("grow", "--gb", gb)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(why, r.stderr)
        self.assertEqual((self.mode()["gb"], os.path.getsize(self.ram_img)), ("12", 11 << 30))
        r = self.run_rrfs("grow", "--gb", "15")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.mode()["gb"], self.mode()["live"], os.path.getsize(self.ram_img)), ("15", "1", 14 << 30))
        self.assertIn("size=15g", open(os.path.join(self.fs, "opts" + key(self.ramdir))).read())
        self.assertTrue(os.path.exists(os.path.join(self.fs, "resized")))
        self.assertEqual(open(os.path.join(self.fs, "growfs.args")).read().split()[-1], self.rr)
        self.assertEqual(open(os.path.join(self.rr, "deps/x")).read(), "kept")
        self.reboot()
        self.assertEqual(self.run_rrfs("mount").returncode, 0)
        self.assertEqual((self.mode()["gb"], os.path.getsize(self.ram_img)), ("15", 14 << 30))

    def test_only_a_live_ram_volume_grows(self):
        r = self.run_rrfs("grow", "--gb", "15")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("no RAM volume in use", r.stderr)

    def test_auto_is_min_48_and_40_pct(self):
        self.assertEqual(self.run_rrfs("create", "--ram").returncode, 0)
        self.assertEqual(self.mode()["gb"], "48")
        os.remove(self.mode_file)
        self.mem_gib(100)
        shutil.rmtree(self.ramdir)
        open(os.path.join(self.fs, "mounted"), "w").close()
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "auto").returncode, 0)
        self.assertEqual(self.mode()["gb"], "40")

    def test_create_persists_the_mode_caps_the_tmpfs_and_writes_the_ram_unit(self):
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode(), {"mode": "ram", "gb": "40", "live": "1"})   # an empty ~/rr: live at once
        self.assertEqual(self.run_rrfs("mode").stdout.strip(), "ram gb=40 live=1")
        self.assertIn("size=40g", open(os.path.join(self.fs, "tmpfs.args")).read())
        self.assertEqual(os.path.getsize(self.ram_img), 39 << 30)    # 1 GB under the tmpfs: it can never fill it
        unit = open(os.path.join(self.tmp, "units", "rd-rrfs.service")).read()
        self.assertIn("ConditionPathExists=%s" % self.mode_file, unit)   # the image is gone after a reboot
        self.assertIn("ExecStop=/usr/local/bin/rd-rrfs save", unit)
        # without default dependencies only this makes systemd stop it (and run the save) at shutdown
        self.assertIn("Conflicts=shutdown.target", unit)
        self.assertIn("systemd-user-sessions.service shutdown.target\n", unit)
        r2 = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r2.returncode, 0, r2.stderr)
        r3 = self.run_rrfs("create", "--ram", "--gb", "30")              # another size: refused
        self.assertNotEqual(r3.returncode, 0)
        self.assertNotEqual(self.run_rrfs("create", "--gb", "20").returncode, 0)   # disk create in RAM mode
        self.assertEqual(self.mode()["gb"], "40")

    def test_a_disk_box_has_no_mode(self):
        self.assertEqual(self.run_rrfs("mode").stdout.strip(), "disk")
        unit_dir = os.path.join(self.tmp, "units")
        self.make_image()
        unit = open(os.path.join(unit_dir, "rd-rrfs.service")).read()
        self.assertNotIn("ExecStop", unit)
        self.assertNotIn("shutdown.target", unit)

    def test_sizes_with_leading_zeros_are_decimal(self):
        r = self.run_rrfs("create", "--ram", "--gb", "040")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["gb"], "40")
        self.assertEqual(os.path.getsize(self.ram_img), 39 << 30)
        self.assertIn("size=40g", open(os.path.join(self.fs, "tmpfs.args")).read())

    def test_a_partial_create_is_never_reused_at_another_size(self):
        """A 48 GB create cut short before its mode file: a 20 GB retry must not keep the 48 GB tmpfs/image."""
        etc = os.path.dirname(self.mode_file)
        open(etc, "w").close()                                       # the mode file cannot be written
        r = self.run_rrfs("create", "--ram", "--gb", "48")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(os.path.getsize(self.ram_img), 47 << 30)
        os.remove(etc)
        r = self.run_rrfs("create", "--ram", "--gb", "20")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["gb"], "20")
        self.assertEqual(os.path.getsize(self.ram_img), 19 << 30)
        self.assertIn("size=20g", open(os.path.join(self.fs, "tmpfs.args")).read())

    def test_the_unit_stops_before_the_kept_dirs_are_unmounted(self):
        """At shutdown the binds must stay until the save (which runs after the runner sessions stop)."""
        esc = os.path.join(self.bin, "systemd-escape")
        with open(esc, "w") as f:      # not systemd's escaping, enough to name each mount apart
            f.write('#!/bin/sh\nfor a; do p=$a; done\nprintf "%s.mount\\n" "$(printf %s "${p#/}" | tr / -)"\n')
        os.chmod(esc, 0o755)
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        unit = open(os.path.join(self.tmp, "units", "rd-rrfs.service")).read()
        after = [ln for ln in unit.splitlines() if ln.startswith("After=")][0].split("=", 1)[1].split()
        rr = os.path.realpath(self.rr).lstrip("/").replace("/", "-")
        for want in ("%s.mount" % rr, "%s-log.mount" % rr, "%s-spool.mount" % rr):
            self.assertIn(want, after)


class RamAuto(RamBase):
    def auto(self, gib, rota, mbps="500"):
        self.mem_gib(gib)
        r = self.run_rrfs("ram-auto", RD_RRFS_ROTA=rota, RD_RRFS_PROBE_MBPS=mbps)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_ram_only_for_big_ram_and_a_slow_root_disk(self):
        self.assertEqual(self.auto(128, "1"), "48")                 # big RAM, rotational
        self.assertEqual(self.auto(100, "1"), "40")
        self.assertEqual(self.auto(128, "0", "52"), "48")           # claims SSD, writes 52 MB/s
        self.assertEqual(self.auto(128, "0", "900"), "0")           # SSD: no change
        self.assertEqual(self.auto(64, "1"), "0")                   # rotational, under 96 GB
        self.assertEqual(self.auto(90, "1"), "0")


class RamBoot(RamBase):
    def setUp(self):
        super().setUp()
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_boot_recreates_the_volume_and_keeps_log_and_state(self):
        self.assertIn(self.rr, self.mounted())
        self.assertIn(os.path.join(self.rr, "log"), self.mounted())
        self.write("log/runs.log", "run 1\nrun 2\n")
        self.write("speed", "1.7\n")
        self.write("pool_version", "12\n")
        self.write("state/app.1234.legacy-peer-deps", "1\n")
        self.store_entry("k1", "app", "S1", {"a.js": "x"})
        self.assertEqual(self.run_rrfs("save").returncode, 0)        # ExecStop at shutdown
        self.write("log/runs.log", "run 1\nrun 2\nrun 3\n")          # logged after the save: on disk already
        self.reboot()
        self.assertEqual(os.listdir(self.rr), [])                    # the empty mountpoint
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.runs_log(), "run 1\nrun 2\nrun 3\n")
        self.assertEqual(open(os.path.join(self.rr, "speed")).read(), "1.7\n")
        self.assertEqual(open(os.path.join(self.rr, "pool_version")).read(), "12\n")
        self.assertTrue(os.path.exists(os.path.join(self.rr, "state/app.1234.legacy-peer-deps")))
        self.assertFalse(os.path.exists(os.path.join(self.rr, "deps", "k1")))   # the cache starts cold
        self.assertTrue(os.path.isdir(os.path.join(self.rr, "slots")))
        self.assertIn("discard", open(os.path.join(self.fs, "mount.args")).read())
        self.assertNotIn("--direct-io", open(os.path.join(self.fs, "losetup.args")).read().splitlines()[-1])
        self.assertEqual(self.run_rrfs("mount").returncode, 0)        # again: a no-op
        self.assertEqual(self.runs_log(), "run 1\nrun 2\nrun 3\n")

    def test_a_failed_log_bind_leaves_rr_unmounted(self):
        self.reboot()
        open(os.path.join(self.fs, "fail-bind"), "w").close()
        r = self.run_rrfs("mount")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot bind", r.stderr)
        self.assertNotIn(self.rr, self.mounted())

    def test_share_and_spool_survive_a_reboot(self):
        """The owner's share switch and the spool (finished detached jobs' results) are not a cache."""
        self.assertIn(os.path.join(self.rr, "spool"), self.mounted())
        self.write("share", "off\n")
        self.assertEqual(self.run_rrfs("save").returncode, 0)        # ExecStop, and rd-doctor's every tick
        self.write("spool/1234.rc", "rc=0\n")                       # after the save: on the root disk already
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.rr, "share")).read(), "off\n")
        self.assertEqual(open(os.path.join(self.rr, "spool/1234.rc")).read(), "rc=0\n")
        os.remove(os.path.join(self.rr, "share"))                    # back to full sharing
        self.assertEqual(self.run_rrfs("save").returncode, 0)
        self.reboot()
        self.assertEqual(self.run_rrfs("mount").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.rr, "share")))

    def test_binding_over_a_spool_with_results_keeps_them(self):
        """A live volume from before the spool was kept (an upgrade in place): `mount` binds it without hiding
        the results already there."""
        spool = os.path.join(self.rr, "spool")
        subprocess.run([os.path.join(self.bin, "umount"), spool], env={**os.environ, "FS": self.fs}, check=True)
        self.write("spool/5678.out", "output\n")                    # on the RAM volume
        self.write("spool/9999.rc", "old\n", root=self.keep)
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(spool, self.mounted())
        self.assertEqual(sorted(os.listdir(spool)), ["5678.out", "9999.rc"])

    def unmount_all(self):
        """A stop with no reboot: the RAM image (and what the rd user left in it) is still there."""
        for m in reversed(self.mounted()):
            if m != self.ramdir:
                subprocess.run([os.path.join(self.bin, "umount"), m], env={**os.environ, "FS": self.fs}, check=True)

    def test_the_restore_never_writes_through_a_planted_symlink(self):
        victim = os.path.join(self.tmp, "victim")
        self.write("victim", "precious\n", root=self.tmp)
        self.write("share", "off\n")
        self.assertEqual(self.run_rrfs("save").returncode, 0)
        os.remove(os.path.join(self.rr, "share"))
        os.symlink(victim, os.path.join(self.rr, "share.rd-rrfs.tmp"))
        self.unmount_all()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(victim).read(), "precious\n")
        self.assertEqual(open(os.path.join(self.rr, "share")).read(), "off\n")

    def test_a_mount_cut_short_before_its_restore_is_finished_by_the_next(self):
        pending = os.path.join(self.keep, "restore-pending")
        self.assertFalse(os.path.exists(pending))                    # cleared once the restore is done
        self.write("share", "off\n")
        self.assertEqual(self.run_rrfs("save").returncode, 0)
        os.remove(os.path.join(self.rr, "share"))                    # killed after the mount and binds,
        open(pending, "w").close()                                   # before the restore
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.rr, "share")).read(), "off\n")
        self.assertFalse(os.path.exists(pending))

    def test_a_kept_dir_moved_while_being_bound_is_not_bound(self):
        spool = os.path.join(self.rr, "spool")
        subprocess.run([os.path.join(self.bin, "umount"), spool], env={**os.environ, "FS": self.fs}, check=True)
        with open(os.path.join(self.fs, "chattr-hook"), "w") as f:
            f.write('d=$(pwd -P); mv "$d" "$d.moved"; mkdir "$d"\n')
        r = self.run_rrfs("mount")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("was moved while being bound", r.stderr)
        self.assertNotIn(spool + ".moved", self.mounted())
        self.assertFalse(os.path.islink(spool + ".moved"))

    def test_a_share_switch_that_cannot_be_put_back_leaves_rr_unmounted(self):
        """No share file reads as full sharing: a boot that cannot restore it must not take runs."""
        self.write("share", "off\n")
        self.assertEqual(self.run_rrfs("save").returncode, 0)
        self.reboot()
        saved = os.path.join(self.keep, "files", "share")
        os.chmod(saved, 0)
        self.addCleanup(os.chmod, saved, 0o600)
        r = self.run_rrfs("mount")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn(self.rr, self.mounted())

    def test_a_symlink_or_another_mount_at_a_kept_dir_is_never_bound_through(self):
        spool = os.path.join(self.rr, "spool")
        subprocess.run([os.path.join(self.bin, "umount"), spool], env={**os.environ, "FS": self.fs}, check=True)
        os.rmdir(spool)
        victim = os.path.join(self.tmp, "victim")
        self.write("x", "mine\n", root=victim)
        os.symlink(victim, spool)                                    # planted by a job
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(os.readlink(spool), os.path.join(self.keep, "spool"))   # the fake bind: to $KEEP
        self.assertEqual(os.listdir(victim), ["x"])

    def test_binding_a_spool_with_results_waits_for_free_slots(self):
        spool = os.path.join(self.rr, "spool")
        subprocess.run([os.path.join(self.bin, "umount"), spool], env={**os.environ, "FS": self.fs}, check=True)
        self.write("spool/5678.out", "output\n")
        open(os.path.join(self.rr, "slots", "0"), "w").close()
        with open(os.path.join(self.rr, "slots", "0"), "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.run_rrfs("mount")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("busy: slot 0 is held", r.stderr)
        self.assertNotIn(spool, self.mounted())
        self.assertEqual(os.listdir(spool), ["5678.out"])
        with open(os.path.join(self.fs, "pids"), "w") as f:            # a runner is running: still busy
            f.write("4242\n")
        r = self.run_rrfs("mount")
        self.assertIn("1 runner(s) running", r.stderr)
        self.assertNotIn(spool, self.mounted())
        os.remove(os.path.join(self.fs, "pids"))
        self.assertEqual(self.run_rrfs("mount").returncode, 0)
        self.assertEqual(os.listdir(spool), ["5678.out"])
        self.assertIn(spool, self.mounted())

    def test_an_empty_unbound_spool_on_a_live_volume_is_bound_only_when_idle(self):
        spool = os.path.join(self.rr, "spool")
        subprocess.run([os.path.join(self.bin, "umount"), spool], env={**os.environ, "FS": self.fs}, check=True)
        with open(os.path.join(self.fs, "pids"), "w") as f:
            f.write("4242\n")
        r = self.run_rrfs("mount")
        self.assertIn("runner(s) running", r.stderr)
        self.assertNotIn(spool, self.mounted())

    def test_mount_on_a_volume_in_use_never_puts_back_a_removed_share_switch(self):
        self.write("share", "off\n")
        self.assertEqual(self.run_rrfs("save").returncode, 0)
        os.remove(os.path.join(self.rr, "share"))                   # the owner, not saved yet
        self.assertEqual(self.run_rrfs("mount").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.rr, "share")))

    def test_boot_shrinks_a_volume_over_half_of_the_ram_now(self):
        self.mem_gib(50)                                             # half = 25 GB; the mode file says 40
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["gb"], "25")
        self.assertIn("size=25g", open(os.path.join(self.fs, "tmpfs.args")).read())
        self.assertEqual(os.path.getsize(self.ram_img), 24 << 30)


class RamCutover(RamBase):
    def setUp(self):
        super().setUp()
        self.basic_rr()
        self.store_entry("k1", "app", "S1", {"a.js": "x"})
        self.write("speed", "2.0\n")
        self.old = self.rr + ".pre-xfs"

    def cut_to_ram(self):
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["live"], "0")                   # ~/rr has data: staged
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.write("log/runs.log", "one\ntwo\n")                     # the final pass must carry it
        r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["live"], "1")
        self.assertIn(os.path.join(self.rr, "log"), self.mounted())
        self.assertEqual(self.runs_log(), "one\ntwo\n")
        self.assertEqual(open(os.path.join(self.keep, "log", "runs.log")).read(), "one\ntwo\n")
        self.assertEqual(tree(os.path.join(self.rr, "deps")), tree(os.path.join(self.rr + ".pre-xfs", "deps"))
                         if os.path.exists(self.old) else tree(os.path.join(self.rr, "deps")))
        return r

    def test_plain_rr_to_ram_then_rollback_keeps_the_log(self):
        self.cut_to_ram()
        self.assertTrue(os.path.isdir(self.old))
        self.write("log/runs.log", "one\ntwo\nthree\n")              # logged on the RAM volume
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertEqual(self.runs_log(), "one\ntwo\nthree\n")
        self.assertFalse(os.path.exists(self.mode_file))
        self.assertEqual(self.mounted(), [])                         # the tmpfs freed too
        self.assertEqual(open(os.path.join(self.rr, "speed")).read(), "2.0\n")

    def test_a_reboot_after_the_cutover_starts_cold_with_the_log(self):
        self.cut_to_ram()
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.runs_log(), "one\ntwo\n")
        self.assertEqual(open(os.path.join(self.rr, "speed")).read(), "2.0\n")   # saved at the cutover
        self.assertFalse(os.path.exists(os.path.join(self.rr, "deps", "k1")))
        self.assertTrue(os.path.isdir(os.path.join(self.old, "deps", "k1")))   # the old copy is untouched

    def test_disk_image_to_ram_then_rollback_then_drop_old(self):
        """A worker already on the disk image (trialvm): that image is the source and the old copy."""
        self.make_image()
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)
        self.assertEqual(self.run_rrfs("drop-old").returncode, 0)
        self.write("deps/k2/node_modules/b.js", "made on the disk image")
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["live"], "0")
        # a reboot while only staged: the box comes back on its disk image
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.rr, "deps/k2/node_modules/b.js")).read(), "made on the disk image")
        self.cut_to_ram()
        self.assertEqual(open(os.path.join(self.rr, "deps/k2/node_modules/b.js")).read(), "made on the disk image")
        self.assertIn("old=1 mode=ram:40:live=1", self.run_rrfs("status").stdout)
        # rollback: the disk image is ~/rr again, with the log lines written on the RAM volume
        self.write("log/runs.log", "one\ntwo\nthree\n")
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mounted(), [self.rr])
        self.assertEqual(self.runs_log(), "one\ntwo\nthree\n")
        self.assertEqual(self.run_rrfs("mode").stdout.strip(), "disk")
        unit = open(os.path.join(self.tmp, "units", "rd-rrfs.service")).read()
        self.assertIn("ConditionPathExists=%s" % self.img, unit)    # boots on the disk image again
        # again, then drop the disk image
        self.cut_to_ram()
        r = self.run_rrfs("drop-old")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.img))
        self.assertIn(self.rr, self.mounted())

    def test_a_cold_cutover_leaves_the_caches_on_the_disk_image_and_rolls_back(self):
        self.make_image()
        for step in ("presync", "cutover", "drop-old"):
            self.assertEqual(self.run_rrfs(step).returncode, 0)
        self.run_rrfs("cutover", "--cold")                                      # no RAM volume: nothing changes
        self.assertTrue(os.path.isdir(os.path.join(self.rr, "deps", "k1")))
        self.write("log/runs.log", "one\n")
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        os.makedirs(os.path.join(self.rr, "slots"), exist_ok=True)
        with open(os.path.join(self.rr, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            r = self.run_rrfs("cutover", "--cold")
            self.assertEqual(r.returncode, 75, r.stderr)
            self.assertEqual(self.mode()["live"], "0")
        r = self.run_rrfs("cutover", "--cold")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("mode=ram:40:live=1", self.run_rrfs("status").stdout)
        self.assertFalse(os.path.exists(os.path.join(self.rr, "deps", "k1")))
        self.assertEqual(self.runs_log(), "one\n")
        self.assertEqual(open(os.path.join(self.rr, "speed")).read(), "2.0\n")
        self.write("log/runs.log", "one\ntwo\n")
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.rr, "deps", "k1")))
        self.assertEqual(self.runs_log(), "one\ntwo\n")

    def test_drop_old_keeps_the_disk_image_unless_rr_is_the_ram_volume(self):
        self.make_image()
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)
        self.assertEqual(self.run_rrfs("drop-old").returncode, 0)
        self.cut_to_ram()
        # the mode file says live, but ~/rr is the disk image again (by hand): nothing is deleted
        subprocess.run([os.path.join(self.bin, "umount"), os.path.join(self.rr, "log")], env={**os.environ, "FS": self.fs}, check=True)
        subprocess.run([os.path.join(self.bin, "umount"), self.rr], env={**os.environ, "FS": self.fs}, check=True)
        dev = open(os.path.join(self.fs, "loop" + key(self.img))).read().strip()
        subprocess.run([os.path.join(self.bin, "mount"), dev, self.rr], env={**os.environ, "FS": self.fs}, check=True)
        r = self.run_rrfs("drop-old")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(os.path.exists(self.img))

    def test_a_failed_verify_rolls_back_to_staged(self):
        os.makedirs(os.path.join(self.rr, "state"))
        os.chmod(os.path.join(self.rr, "state"), 0o500)
        self.addCleanup(os.chmod, os.path.join(self.rr, "state"), 0o700)
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        r = self.run_rrfs("cutover")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("rolling back", r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertEqual(self.mode()["live"], "0")
        self.assertNotIn(self.rr, self.mounted())
        self.assertEqual(self.runs_log(), "one\n")
        os.chmod(os.path.join(self.fs, "vol" + key(self.ram_img), "state"), 0o700)

    def test_create_over_an_unmounted_disk_image_stays_staged(self):
        """A disk-mode box whose image did not mount also shows an empty ~/rr: its data is in the image."""
        shutil.rmtree(self.rr)
        os.makedirs(self.rr)
        with open(self.img, "wb") as f:
            f.truncate(20 << 30)
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode()["live"], "0")

    def test_create_refuses_while_an_earlier_old_copy_exists(self):
        """A rollback would take ~/rr.pre-xfs (from the disk-image cutover) for this cutover's old copy."""
        os.makedirs(os.path.join(self.old, "deps"))
        r = self.run_rrfs("create", "--ram", "--gb", "40")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("drop-old first", r.stderr)
        self.assertFalse(os.path.exists(self.mode_file))

    def test_rollback_of_a_busy_volume_fails_and_leaves_it_live(self):
        self.cut_to_ram()
        with open(os.path.join(self.fs, "busy"), "w") as f:            # a process holds the volume
            f.write(self.rr + "\n")
        r = self.run_rrfs("rollback")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("cannot unmount %s" % self.rr, r.stderr)
        self.assertEqual(self.mode()["live"], "1")
        self.assertIn(self.rr, self.mounted())
        self.assertIn(os.path.join(self.rr, "log"), self.mounted())     # the log bind is back
        self.assertTrue(os.path.isdir(self.old))
        os.remove(os.path.join(self.fs, "busy"))
        self.write("log/runs.log", "one\ntwo\nthree\n")
        self.assertEqual(self.run_rrfs("rollback").returncode, 0)
        self.assertEqual(self.runs_log(), "one\ntwo\nthree\n")

    def test_rollback_refuses_while_a_slot_is_held(self):
        self.cut_to_ram()
        with open(os.path.join(self.rr, "slots", "1"), "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertEqual(self.mode()["live"], "1")
        self.assertIn(os.path.join(self.rr, "log"), self.mounted())

    def test_a_copy_never_overwrites_a_newer_keep_log(self):
        """The RAM volume logged into $KEEP/log after this ~/rr was copied: an exact copy would delete lines."""
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        keep_log = os.path.join(self.keep, "log", "runs.log")
        with open(keep_log, "w") as f:
            f.write("one\nlogged on the RAM volume\n")
        os.utime(keep_log, (2000000000, 2000000000))
        r = self.run_rrfs("presync")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is newer than", r.stderr)
        self.assertEqual(open(keep_log).read(), "one\nlogged on the RAM volume\n")

    def test_boot_puts_back_a_cutover_cut_short_before_it_went_live(self):
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        before = tree(self.rr)
        os.rename(self.rr, self.old)                                    # power lost right after the move
        os.makedirs(self.rr)
        self.reboot()
        r = self.run_rrfs("mount")
        self.assertEqual(r.returncode, 0, r.stderr)                     # staged: the old copy goes back
        self.assertEqual(tree(self.rr), before)
        self.assertFalse(os.path.exists(self.old))
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(tree(self.rr), before)
        self.assertFalse(os.path.exists(self.mode_file))

    def test_a_populated_rr_beside_the_old_copy_is_refused(self):
        """Both hold data: neither boot nor rollback may pick one silently."""
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        os.rename(self.rr, self.old)
        self.write("log/runs.log", "written after\n")
        for cmd in ("mount", "rollback"):
            r = self.run_rrfs(cmd)
            self.assertNotEqual(r.returncode, 0, cmd)
            self.assertIn("both hold data", r.stderr)
        self.assertTrue(os.path.isdir(os.path.join(self.old, "deps", "k1")))
        self.assertEqual(self.runs_log(), "written after\n")

    def disk_image_staged_for_ram(self):
        self.make_image()
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.assertEqual(self.run_rrfs("cutover").returncode, 0)
        self.assertEqual(self.run_rrfs("drop-old").returncode, 0)
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.mode()["live"], "0")

    def umount_rr(self):
        subprocess.run([os.path.join(self.bin, "umount"), self.rr], env={**os.environ, "FS": self.fs}, check=True)

    def test_an_unmounted_disk_image_is_never_taken_for_an_empty_source(self):
        self.disk_image_staged_for_ram()
        self.umount_rr()                                                # the image did not mount: ~/rr is empty
        r = self.run_rrfs("presync")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not mounted at", r.stderr)
        # staged while mounted, then the image goes away before the switch
        subprocess.run([os.path.join(self.bin, "mount"), open(os.path.join(self.fs, "loop" + key(self.img))).read().strip(),
                        self.rr], env={**os.environ, "FS": self.fs}, check=True)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        self.umount_rr()
        r = self.run_rrfs("cutover")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not mounted at", r.stderr)
        self.assertFalse(os.path.exists(self.old))
        self.assertEqual(self.mode()["live"], "0")

    def test_cutover_moves_the_spool_to_the_root_disk_and_rollback_brings_it_back(self):
        self.write("spool/aaaa.rc", "rc=0\n")
        self.cut_to_ram()
        self.assertIn(os.path.join(self.rr, "spool"), self.mounted())
        self.assertEqual(open(os.path.join(self.keep, "spool", "aaaa.rc")).read(), "rc=0\n")
        self.write("spool/bbbb.rc", "rc=1\n")                          # a result while on the RAM volume
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(os.listdir(os.path.join(self.rr, "spool"))), ["aaaa.rc", "bbbb.rc"])

    def test_rollback_carries_the_share_switch_set_on_the_ram_volume(self):
        self.write("share", "low\n")                                  # the old copy's
        self.cut_to_ram()
        self.write("share", "off\n")                                  # the owner, on the RAM volume
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(self.rr, "share")).read(), "off\n")

    def test_rollback_carries_a_removed_share_switch(self):
        self.write("share", "off\n")
        self.cut_to_ram()
        os.remove(os.path.join(self.rr, "share"))
        self.assertEqual(self.run_rrfs("rollback").returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.rr, "share")))

    def test_a_commit_that_cannot_be_written_puts_rr_straight_back(self):
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        before = tree(self.rr)
        etc = os.path.dirname(self.mode_file)
        os.chmod(etc, 0o555)                                         # the mode file cannot change
        self.addCleanup(os.chmod, etc, 0o755)
        r = self.run_rrfs("cutover")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(tree(self.rr), before)
        self.assertFalse(os.path.exists(self.old))
        self.assertNotIn(self.rr, self.mounted())
        self.assertEqual(self.mode()["live"], "0")

    def test_a_tmpfs_that_cannot_be_freed_keeps_rollback_retryable(self):
        self.cut_to_ram()
        with open(os.path.join(self.fs, "busy"), "w") as f:
            f.write(self.ramdir + "\n")
        r = self.run_rrfs("rollback")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("rollback again", r.stderr)
        self.assertEqual(self.mode()["live"], "0")
        self.assertEqual(open(os.path.join(self.rr, "speed")).read(), "2.0\n")   # ~/rr is the old copy
        os.remove(os.path.join(self.fs, "busy"))
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.mode_file))
        self.assertEqual(self.mounted(), [])

    def test_a_staged_volume_after_a_reboot_fits_the_ram_now(self):
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.reboot()
        self.mem_gib(50)
        r = self.run_rrfs("presync")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mode(), {"mode": "ram", "gb": "25", "live": "0"})
        self.assertIn("size=25g", open(os.path.join(self.fs, "tmpfs.args")).read())

    def test_rollback_never_copies_through_a_symlinked_log(self):
        self.cut_to_ram()
        victim = os.path.join(self.tmp, "elsewhere")
        self.write("precious", "keep me\n", root=victim)
        shutil.rmtree(os.path.join(self.old, "log"))
        os.symlink(victim, os.path.join(self.old, "log"))              # planted by a job in the old ~/rr
        self.write("log/runs.log", "one\ntwo\nthree\n")
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(open(os.path.join(victim, "precious")).read(), "keep me\n")
        self.assertFalse(os.path.islink(os.path.join(self.rr, "log")))
        self.assertEqual(self.runs_log(), "one\ntwo\nthree\n")

    def test_rollback_keeps_every_line_logged_while_the_log_was_reachable(self):
        """A run that ends during the rollback logs through ~/rr/log as long as it is the bind: every line it
        managed to write must be in the log rollback restores."""
        self.cut_to_ram()
        fake = os.path.join(self.bin, "rsync-late")
        with open(fake, "w") as f:      # a real copy; right after the copy out of the keep log, a run logs
            f.write('#!/bin/sh\n/usr/bin/rsync "$@"; rc=$?\n'
                    'case " $* " in *" %s/log/ "*) [ -e "$FS/late-tried" ] || { touch "$FS/late-tried"\n'
                    '  [ -d "%s/log" ] && printf "late\\n" >> "%s/log/runs.log" && touch "$FS/late-ok"; } ;; esac\n'
                    'exit $rc\n' % (self.keep, self.rr, self.rr))
        os.chmod(fake, 0o755)
        self.write("log/runs.log", "one\ntwo\nthree\n")
        r = self.run_rrfs("rollback", RD_RRFS_RSYNC=fake)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(self.fs, "late-tried")))
        want = "one\ntwo\nthree\n" + ("late\n" if os.path.exists(os.path.join(self.fs, "late-ok")) else "")
        self.assertEqual(self.runs_log(), want)

    def test_rollback_of_a_staged_volume_abandons_it(self):
        self.assertEqual(self.run_rrfs("create", "--ram", "--gb", "40").returncode, 0)
        self.assertEqual(self.run_rrfs("presync").returncode, 0)
        r = self.run_rrfs("rollback")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.mounted(), [])
        self.assertFalse(os.path.exists(self.mode_file))
        self.assertEqual(self.runs_log(), "one\n")


if __name__ == "__main__":
    unittest.main()
