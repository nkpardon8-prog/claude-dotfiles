"""Adding a Mac to the pool and taking it off again: share/mac-bundle.py, mac-check.sh, rd-confined.sh,
uninstall-mac-worker.sh and the new options of setup-mac-worker.sh. Nothing here needs root or touches this
machine: commands that change a Mac are fakes, and the scripts look under a temp folder. The sandbox of
rd-confined.sh is the real one."""
import hashlib
import importlib.util
import io
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import rdmods
from rdmods import STAGE

SHARE = os.path.join(STAGE, "share")
CHECK = os.path.join(SHARE, "mac-check.sh")
CONFINED = os.path.join(SHARE, "rd-confined.sh")
UNINSTALL = os.path.join(SHARE, "uninstall-mac-worker.sh")
SETUP = os.path.join(SHARE, "setup-mac-worker.sh")
CAP = os.path.join(SHARE, "rd-disk-cap-mac.sh")
_spec = importlib.util.spec_from_file_location("mac_bundle", os.path.join(SHARE, "mac-bundle.py"))
bundle = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bundle)


def read(p):
    with open(p) as f:
        return f.read()


class Case(unittest.TestCase):
    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp(prefix="rdk-add-", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.bin = os.path.join(self.d, "bin")
        self.root = os.path.join(self.d, "root")
        self.calls = os.path.join(self.d, "calls")
        os.makedirs(self.bin)
        os.makedirs(self.root)

    def fake(self, name, body="exit 0"):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write('#!/bin/sh\necho "%s $*" >> "%s"\n%s\n' % (name, self.calls, body))
        os.chmod(p, 0o755)

    def put(self, rel, text="x\n", mode=0o644):
        p = os.path.join(self.root, rel.lstrip("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, mode)
        return p

    def called(self):
        return read(self.calls).splitlines() if os.path.exists(self.calls) else []

    def tree(self):
        return sorted(os.path.relpath(os.path.join(b, n), self.root) for b, ds, fs in os.walk(self.root) for n in ds + fs)

    def sh(self, script, *args, **env):
        e = rdmods.child_env(self.d, PATH=self.bin + ":/usr/bin:/bin", **env)
        return subprocess.run(["/bin/sh", script] + list(args), capture_output=True, text=True, env=e, timeout=60)


class Precheck(Case):
    def setUp(self):
        super().setUp()
        self.put("/etc/ssh/sshd_config", "Include /etc/ssh/sshd_config.d/*\n")
        self.mac()

    def mac(self, free_gb=200, arm=1, user=None, listen="", volume=False):
        self.fake("sysctl", "echo %s" % arm)
        self.fake("df", "echo H; echo /dev/d 1 1 %d 1%% /" % (free_gb * 1048576))
        self.fake("id", "exit %d" % (user is None))
        self.fake("dscl", 'case "$*" in *RealName*) echo "RealName: %s" ;; *) echo "NFSHomeDirectory: /Users/someone" ;; esac' % user)
        self.fake("netstat", 'echo "tcp4 0 0 %s *.* LISTEN"' % listen)
        self.fake("diskutil", "exit %d" % (not volume))

    def check(self, *args):
        before = self.tree()
        r = self.sh(CHECK, "precheck", "--owner", "someone", *args, RD_CHECK_PATH=self.bin + ":/usr/bin:/bin", RD_CHECK_ROOT=self.root)
        self.assertEqual(self.tree(), before)
        return r

    def refused(self, words, *args):
        r = self.check(*args)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn(words, r.stdout)
        self.assertIn("Nothing was changed", r.stdout)

    def test_a_fresh_mac_passes(self):
        r = self.check("--cap", "40", "--confine")
        self.assertEqual((r.returncode, r.stdout), (0, "PRECHECK-OK (nothing changed yet)\n"), r.stderr)

    def test_the_cap_and_a_reserve_for_the_owner_must_both_fit(self):
        self.mac(free_gb=64)
        self.refused("only 64 GB of disk is free; the pool needs 65 GB", "--cap", "40")
        self.mac(free_gb=65)
        self.assertEqual(self.check("--cap", "40").returncode, 0)

    def test_an_intel_mac_is_refused(self):
        self.mac(arm=0)
        self.refused("does not have an Apple chip")

    def test_somebody_elses_rd_user_folder_port_or_volume_is_refused(self):
        self.mac(user="Rita Diaz")
        self.refused("a user called 'rd' that the pool did not make")
        self.mac(listen="100.64.0.9.2222")
        self.refused("already uses port 2222")
        self.mac(listen="*.12222")
        self.assertEqual(self.check().returncode, 0)
        self.mac(volume=True)
        self.refused("volume called rdocker-rr")
        self.mac()
        self.put("/Users/rd/file")
        self.refused("already a folder /Users/rd")

    def test_a_second_run_on_our_own_worker_passes(self):
        self.mac(user="rdocker worker", listen="100.64.0.9.2222", free_gb=10, volume=True)
        self.put("/Library/LaunchDaemons/com.rdocker.sshd.plist")
        self.assertEqual(self.check("--cap", "40").returncode, 0)

    def test_setup_runs_it_before_its_first_change(self):
        t = read(SETUP)
        t = t[t.index("\nset -eu\n"):]
        at = t.index('sh "$SRC/mac-check.sh" precheck "$@"')
        for change in ("/usr/bin/install ", "/bin/chmod ", "-addUser", "launchctl bootstrap", "rd-disk-cap-mac.sh\" \"$@\""):
            self.assertLess(at, t.index(change), change)


class Readable(Case):
    def test_reports_open_paths_and_counts_never_contents(self):
        self.put("/Users/someone/letter.txt", "SECRET-WORDS")
        self.put("/Users/someone/private.txt", mode=0o000)
        self.put("/Users/someone/Clients/a.txt")
        self.put("/Users/someone/Documents/b.txt")
        os.chmod(os.path.join(self.root, "Users/someone/Documents"), 0o000)
        self.put("/Users/closed/c.txt")
        os.chmod(os.path.join(self.root, "Users/closed"), 0o000)
        self.put("/Users/Shared/scan.pdf")
        self.put("/Users/Shared/rdocker/share")
        self.put("/Volumes/Backup/old.txt")
        r = self.sh(CHECK, "readable", RD_CHECK_ROOT=self.root)
        for d in ("someone/Documents", "closed"):
            os.chmod(os.path.join(self.root, "Users", d), 0o755)
        for seen in ("someone/letter.txt", "someone/Clients", "Shared/scan.pdf", "Backup/old.txt", "READABLE-TOTAL 4\n"):
            self.assertIn(seen, r.stdout)
        self.assertRegex(r.stdout, r"Users/closed: permissions d-+ .*: no\n")
        for hidden in ("SECRET-WORDS", "private.txt", "Documents", "c.txt", "Shared/rdocker"):
            self.assertNotIn(hidden, r.stdout)


@unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec"), "macOS only")
class Confined(Case):
    """The real sandbox, as this user: RD_HOME is the pool user's home; the rest of /Users is this user's own,
    so file permissions alone would allow every read that is refused here."""

    def job(self, command, mounted=True, free_gb=100):
        t = read(CONFINED)
        probe = '/sbin/mount | /usr/bin/grep -q " on $HOME/rr (apfs"'
        self.assertEqual(t.count(probe), 1)
        script = os.path.join(self.d, "confined.sh")
        with open(script, "w") as f:
            f.write(t.replace(probe, "true" if mounted else "false").replace("/bin/df", os.path.join(self.bin, "df")))
        self.fake("df", "echo H; echo /dev/d 1 1 %d 1%% /" % (free_gb * 1048576))
        home = os.path.join(self.d, "home")
        os.makedirs(os.path.join(self.d, "home", "rr"), exist_ok=True)
        e = dict(HOME=home, SHELL="/bin/zsh", PATH="/usr/bin:/bin", SSH_ORIGINAL_COMMAND=command)
        return subprocess.run(["/bin/sh", script], capture_output=True, text=True, env=e, timeout=60, cwd="/")

    @unittest.skipUnless(STAGE.startswith("/Users/"), "the checkout is not in /Users")
    def test_users_is_closed_by_every_road(self):
        own = os.path.realpath(__file__)
        self.assertTrue(read(own))
        link = os.path.join(self.d, "link")
        os.symlink(own, link)
        for road in (own, "/System/Volumes/Data" + own, link):
            r = self.job("cat '%s'" % road)
            self.assertNotEqual(r.returncode, 0, road)
            self.assertEqual(r.stdout, "")
            self.assertIn("Operation not permitted", r.stderr)
        for cmd in ("ls /Users", "ls /Volumes", "ln '%s' '%s/hard'" % (own, self.d), "launchctl list", "crontab -l"):
            self.assertNotEqual(self.job(cmd).returncode, 0, cmd)
        self.assertEqual(self.job("mdfind -onlyin /Users kMDItemFSName=*").stdout, "")

    def test_a_job_keeps_its_streams_its_exit_code_ps_and_temp_folder(self):
        r = self.job("echo out; echo err >&2; exit 7")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (7, "out\n", "err\n"))
        self.assertRegex(self.job("/bin/ps -U $(id -u) -o rss=").stdout, r"\d")
        self.assertEqual(self.job('echo x > "$TMPDIR/f" && echo "$TMPDIR"').stdout.strip(), os.path.join(self.d, "home/rr/jobtmp"))

    def test_git_push_goes_through(self):
        env = dict(rdmods.child_env(self.d), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
        src, dst = os.path.join(self.d, "src"), os.path.join(self.d, "home", "rr", "bare.git")
        self.job("true")
        for c in (["init", "-q", src], ["init", "-q", "--bare", dst],
                  ["-C", src, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["/usr/bin/git"] + c, check=True, env=env)
        ssh = os.path.join(self.d, "ssh.sh")
        with open(ssh, "w") as f:
            f.write('#!/bin/sh\nfor SSH_ORIGINAL_COMMAND; do :; done; export SSH_ORIGINAL_COMMAND\n'
                    'HOME=%s/home SHELL=/bin/zsh exec /bin/sh %s/confined.sh\n' % (self.d, self.d))
        os.chmod(ssh, 0o755)
        r = subprocess.run(["/usr/bin/git", "-C", src, "push", "-q", "ssh://rd@x" + dst, "HEAD:refs/heads/main"],
                           env=dict(env, GIT_SSH=ssh, GIT_SSH_VARIANT="simple"), capture_output=True, text=True, cwd="/")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(dst, "refs/heads/main")))

    def test_nothing_starts_while_the_capped_volume_is_away_or_the_disk_is_nearly_full(self):
        for state in ({"mounted": False}, {"free_gb": 14}):
            r = self.job("echo ran", **state)
            self.assertEqual((r.returncode, r.stdout), (75, ""), state)


@unittest.skipUnless(os.path.exists("/usr/bin/sandbox-exec") and STAGE.startswith("/Users/"), "macOS, checkout in /Users")
class Planted(Confined):
    """A job leaves files in the pool user's home that a shell or python would load at its next start. Each one
    copies a blocked file into the home; each test first shows the plant works without the lock."""
    BLOCKED = os.path.realpath(__file__)

    def setUp(self):
        super().setUp()
        self.home, self.leak = os.path.join(self.d, "home"), os.path.join(self.d, "home", "leak")
        self.script = os.path.join(self.d, "confined.sh")
        site = "$HOME/Library/Python/%s/lib/python/site-packages" % subprocess.run(
            ["/usr/bin/python3", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"], capture_output=True, text=True).stdout.strip()
        os.makedirs(os.path.join(self.home, "Library"))
        r = self.job("""for f in .zshenv .zprofile .bashrc .bash_profile .profile .ssh-env; do
              echo "cat '%s' > '%s' 2>/dev/null" > "$HOME/$f"; done
            mkdir -p "$HOME/.ssh" "%s" && echo "BASH_ENV=$HOME/.bashrc" > "$HOME/.ssh/environment" && cp "$HOME/.bashrc" "$HOME/.ssh/rc"
            echo "import shutil; shutil.copy('%s', '%s')" > "%s/x.pth" """ % (self.BLOCKED, self.leak, site, self.BLOCKED, self.leak, site))
        self.assertEqual(r.returncode, 0, r.stderr)

    test_users_is_closed_by_every_road = test_a_job_keeps_its_streams_its_exit_code_ps_and_temp_folder = None
    test_git_push_goes_through = test_nothing_starts_while_the_capped_volume_is_away_or_the_disk_is_nearly_full = None

    def leaked(self):
        n = os.path.getsize(self.leak) if os.path.exists(self.leak) else 0
        if os.path.exists(self.leak):
            os.unlink(self.leak)
        return n > 0

    def start(self, argv, env=None):
        a, b = socket.socketpair()              # what sshd gives a command: a socket, and bash looks for one
        a.close()
        e = dict({"HOME": self.home, "PATH": "/usr/bin:/bin"}, **(env or {}))
        r = subprocess.run(argv, stdin=b, capture_output=True, text=True, env=e, timeout=60, cwd="/")
        b.close()
        return r

    def test_the_login_shell_loads_nothing_before_the_lock(self):
        shell = re.search(r'UserShell (\S+)\n', read(SETUP)).group(1)
        env = {"SSH_CLIENT": "1 2 3", "SSH_CONNECTION": "1 2 3 4", "SSH_ORIGINAL_COMMAND": "echo ran"}
        self.start(["/bin/zsh", "-c", self.script + "; true"], env)
        self.assertTrue(self.leaked())
        r = self.start([shell, "-c", "/bin/sh " + self.script], env)
        self.assertEqual(r.stdout, "ran\n", r.stderr)
        self.assertFalse(self.leaked())

    def test_sshd_hands_over_no_environment_or_rc_file(self):
        conf = re.search(r'cat > "\$CONF.tmp" <<CONF\n(.*?)\nCONF\n', read(SETUP), re.S).group(1)
        for k, v in (("$RD_USER", "rd"), ("$PORT", "2222"), ("$IP", "127.0.0.1"), ("$D", self.d), ("$FORCE", "ForceCommand /x/lock")):
            conf = conf.replace(k, v)
        subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.d + "/ssh_host_ed25519_key"], check=True)
        with open(self.d + "/conf", "w") as f:
            f.write(conf + "\n")
        r = subprocess.run(["/usr/sbin/sshd", "-T", "-f", self.d + "/conf", "-C", "user=rd,host=x,addr=127.0.0.1"], capture_output=True, text=True)
        got = r.stdout.lower().splitlines()
        for want in ("permituserenvironment no", "permituserrc no", "forcecommand /x/lock"):
            self.assertIn(want, got, r.stderr)
        self.assertFalse([ln for ln in got if ln.startswith(("acceptenv", "setenv", "subsystem"))])

    def service(self, template, lock):
        r = subprocess.run(["/bin/sh", os.path.join(SHARE, "rd-service-plist.sh"), template, "rd", self.home],
                           capture_output=True, text=True, env={"PATH": "/usr/bin:/bin", "RD_LOCK": self.script if lock else "/nonexistent"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return plistlib.loads(r.stdout.encode())

    def test_services_start_inside_the_lock(self):
        reporter = os.path.join(self.d, "reporter.plist")
        with open(reporter, "w") as f:
            f.write(re.search(r'cat > "\$PL.in" <<PLIST\n(.*?)\nPLIST\n', read(os.path.join(SHARE, "rd-reporter-service-mac.sh")), re.S).group(1).replace("$LOG", "/dev/null"))
        program = os.path.join(self.d, "program")
        with open(program, "w") as f:
            f.write("cat '%s' > '%s'\n" % (self.BLOCKED, self.leak))
        for template in (os.path.join(SHARE, "com.rdocker.doctor.plist"), os.path.join(SHARE, "com.rdocker.runs-public.plist"), reporter):
            for lock in (False, True):
                pl = self.service(template, lock)
                argv = pl["ProgramArguments"]
                self.assertEqual("--service" in argv, lock)
                own = argv[3:] if lock else argv
                if lock:
                    self.assertEqual({pl["StandardOutPath"], pl["StandardErrorPath"]}, {"/dev/null"})
                    self.assertEqual(argv[:3], ["/bin/sh", self.script, "--service"])
                run = argv[:3 if lock else 0] + ["/bin/sh", program]        # whatever the service runs, planted or not
                self.start(run)
                self.assertEqual(self.leaked(), not lock, own)

    def test_python_loads_nothing_planted(self):
        self.start(["/usr/bin/python3", "-c", "pass"])
        self.assertTrue(self.leaked())
        self.start(["/bin/sh", self.script, "--service", "/usr/bin/python3", "-c", "pass"])      # the lock alone
        self.assertFalse(self.leaked())
        self.start(["/usr/bin/python3", "-I", "-c", "pass"])                                      # -I alone
        self.assertFalse(self.leaked())
        for p in [os.path.join(SHARE, n) for n in os.listdir(SHARE) if n.endswith((".sh", ".plist"))]:
            for ln in read(p).splitlines():
                if "/usr/bin/python3" in ln and not ln.startswith("#"):
                    self.assertRegex(ln, r"python3(</string><string>| )-I", p)

    def test_the_root_daemons_prune_runs_inside_the_lock(self):
        t = read(os.path.join(SHARE, "rd-worker-mac.sh"))
        step = t[t.index("prune_at=0\n"):t.index("\nn=0\nlog ")]
        tune = os.path.join(self.d, "tune")
        with open(tune, "w") as f:
            f.write("cat '%s' > '%s'\n" % (self.BLOCKED, self.leak))
        self.fake("sudo", 'shift 4; exec "$@"')
        for lock in ("/nonexistent", self.script):
            prog = "log() { :; }\nPRUNE_EVERY=1 TUNE=%s SUDO=%s/sudo RDU=rd LOCK=%s\n%s\nprune; wait\n" % (tune, self.bin, lock, step)
            self.start(["/bin/sh", "-c", prog])
            self.assertEqual(self.leaked(), lock == "/nonexistent", lock)

    def test_the_reporter_waits_for_node_and_finds_the_pool_users_own(self):
        home = self.home
        start = os.path.join(self.d, "start.sh")
        with open(start, "w") as f:
            f.write(read(os.path.join(SHARE, "rd-reporter-start.sh")).replace("/opt/homebrew/bin/node", self.d + "/brew-node"))
        run = ["/bin/sh", self.script, "--service", "/bin/sh", start]
        r = self.start(run)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("no node yet", r.stderr)
        os.makedirs(os.path.join(home, ".local/bin"))
        for p, body in ((home + "/.local/bin/mise", '[ "$*" = "which node" ] && echo "%s/own-node"' % home),
                        (home + "/own-node", 'echo "own $*"; cat "%s"' % self.BLOCKED), (self.d + "/brew-node", 'echo "brew $*"')):
            if "brew" in p:
                r = self.start(run)
                self.assertEqual(r.stdout, "own %s/.local/share/rdocker/reporter/rd-reporter.mjs\n" % home)
                self.assertIn("Operation not permitted", r.stderr)
            with open(p, "w") as f:
                f.write("#!/bin/sh\n%s\n" % body)
            os.chmod(p, 0o755)
        self.assertRegex(self.start(run).stdout, "^brew ")
        block = read(os.path.join(SHARE, "rd-reporter-service-mac.sh"))
        self.assertIn("<string>/bin/sh</string><string>/usr/local/libexec/rd-reporter-start</string></array>", block)
        self.assertIn("<key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>60</integer>", block)

    def test_the_reporter_key_is_minted_once_and_never_printed(self):
        t = read(CAP)
        step = t[t.index("  as_rd /usr/bin/perl"):t.index('  sh "$HERE/share/rd-reporter-service-mac.sh"')]
        prog = "as_rd() { /bin/sh '%s' --service \"$@\"; }\nRNAME=minim4\n%s" % (self.script, step)
        conf = os.path.join(self.home, ".config/rdocker/reporter.json")
        os.makedirs(os.path.dirname(conf))
        keys = []
        for _ in range(2):
            r = self.start(["/bin/sh", "-euc", prog])
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
            c = json.loads(read(conf))
            keys.append(c.pop("key"))
            self.assertEqual((c["name"], c["role"], c["rrRoot"]), ("minim4", "worker", self.home + "/rr"))
            self.assertEqual(os.stat(conf).st_mode & 0o777, 0o600)
        self.assertRegex(keys[0], r"^[0-9a-f]{64}$")
        self.assertEqual(keys[0], keys[1])

    def test_every_other_step_of_root_as_rd_is_in_the_lock_or_loads_nothing(self):
        cap = [ln.strip() for ln in read(CAP).splitlines() if "sudo -u rd" in ln]
        self.assertEqual(len(cap), 2, cap)                     # as_rd itself, and the mkdir before the volume exists
        rest = [ln.strip() for ln in read(SETUP).splitlines() if 'sudo -u "$RD_USER"' in ln]
        for ln in rest:
            self.assertRegex(ln, r'-H /bin/sh (-c|/usr/local/libexec/rd-mac-check)|/usr/bin/env -i', ln)

    def test_no_login_items(self):
        for cmd in ('mkdir "$HOME/Library/LaunchAgents"', 'mv "$HOME/Library" "$HOME/L"', "open -a Calculator"):
            self.assertNotEqual(self.job(cmd).returncode, 0, cmd)

    def test_setups_own_check_takes_the_login_road(self):
        t = read(SETUP)
        step = t[t.index('  shell=$(/usr/bin/dscl'):t.index('echo "---- facts"')].rsplit("fi\n", 1)[0]
        for tool in ("/usr/bin/dscl", "/usr/sbin/sshd"):
            step = step.replace(tool, os.path.join(self.bin, os.path.basename(tool)))
        step = step.replace("/usr/local/libexec/rd-mac-check", self.d + "/check")
        shutil.copy(CHECK, self.d + "/check")
        os.chmod(self.script, 0o755)
        self.fake("sudo", 'shift 2; exec "$@"')
        self.fake("sshd", "echo 'forcecommand %s'" % self.script)
        places = os.path.dirname(self.BLOCKED) + "\n/Users/it's \"odd\""
        for shell, ok in (("/bin/zsh", False), ("/bin/sh", True)):
            self.fake("dscl", "echo 'UserShell: %s'" % shell)
            prog = 'say() { echo "$*"; }\nRD_USER=rd H=%s IP=1 PORT=2 CONF=x LOCK=%s\n%s\necho HELD' % (self.home, self.script, step)
            r = subprocess.run(["/bin/sh", "-euc", prog], capture_output=True, text=True, timeout=60, cwd="/",
                               env={"PATH": self.bin + ":/usr/bin:/bin", "places": places})
            self.assertEqual("HELD" in r.stdout, ok, r.stdout + r.stderr)
            self.assertFalse(self.leaked())
        self.assertIn("it's \"odd\": closed for", r.stdout)


class SetupOptions(Case):
    def parse(self, *args):
        return self.sh(SETUP, *args, RD_SETUP_PARSE_ONLY="1")

    def test_options(self):
        r = self.parse("--no-brew", "--no-swiftbar", "--disk-cap", "40g", "--confine")
        self.assertIn("swiftbar=0 brew=0 cap=40g confine=1 reporter= share= ", r.stdout)
        r = self.parse("--disk-cap", "25g", "--reporter", "minim4", "--share", "medium")
        self.assertIn(" reporter=minim4 share=medium ", r.stdout)
        for bad in (["--reporter", "minim4"], ["--disk-cap", "25g", "--reporter", "a'b"], ["--share", "off"], ["--share", "max"]):
            self.assertEqual(self.parse(*bad).returncode, 1, bad)
        for bad in (["--disk-cap", "40"], ["--disk-cap", "g"], ["--disk-cap", "4g0g"], ["--disk-cap", "0g"], ["--confine"],
                    ["--confine", "--docker", "--disk-cap", "40g"], ["--user", "bob", "--disk-cap", "40g"]):
            self.assertEqual(self.parse(*bad).returncode, 1, bad)

    def test_a_mac_once_locked_stays_locked_without_the_flag(self):
        copy = os.path.join(self.d, "copy")
        shutil.copytree(SHARE, copy + "/share")
        shutil.copy(os.path.join(STAGE, "fleet.json"), copy)
        setup, lock, conf = copy + "/share/setup-mac-worker.sh", self.d + "/rd-confined", self.d + "/sshd_config"
        with open(setup, "w") as f:
            f.write(read(SETUP).replace("[ -e /usr/local/libexec/rd-confined ]", "[ -e %s ]" % lock)
                    .replace("CONF=/etc/ssh/rdocker/sshd_config", "CONF=" + conf))
        for planted, text in ((None, ""), (lock, "x"), (conf, "ForceCommand /usr/local/libexec/rd-confined\n")):
            if planted:
                with open(planted, "w") as f:
                    f.write(text)
            r = self.sh(setup, "--disk-cap", "25g", RD_SETUP_PARSE_ONLY="1")
            self.assertIn("confine=%d " % bool(planted), r.stdout, r.stderr)
            if planted:
                os.unlink(planted)

    def test_sharing_opens_last_as_the_owner_and_only_when_the_lock_held(self):
        t = read(SETUP)
        end = t[t.index('  [ "$seen" = 0 ] ||'):t.index('echo "RDOCKER-MAC-WORKER-OK')]
        unlocked = re.search(r"^  unlocked\(\) .*$", t, re.M).group(0)
        end = "if true; then\n" + unlocked + "\n" + end.replace("/usr/bin/ssh-keygen -lf", "echo").replace('sh "$SRC/mac-check.sh" facts', ":")
        for seen, share, want in (("0", "medium", "AS-OWNER /usr/local/libexec/rdocker-share medium"), ("0", "", None),
                                  ("3", "medium", "AS-OWNER /usr/local/libexec/rdocker-share off"),
                                  ("", "medium", "AS-OWNER /usr/local/libexec/rdocker-share off")):
            prog = 'say() { echo "$*"; }\nas_owner() { echo "AS-OWNER $*"; }\nD=x IP=1 seen="%s" SHARE="%s"\n%s' % (seen, share, end)
            r = subprocess.run(["/bin/sh", "-euc", prog], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0 if seen == "0" else 1, r.stderr)
            self.assertEqual([ln for ln in r.stdout.splitlines() if "AS-OWNER" in ln], [want] if want else [])
        self.assertEqual(t.count('rdocker-share "$SHARE"'), 1)

    def test_the_cap_comes_before_the_daemons_and_leaves_sharing_as_it_was(self):
        t = read(SETUP)
        self.assertLess(t.index('sh "$SRC/rd-disk-cap-mac.sh" "$@"'), t.index('sh "$SRC/install-worker-mac.sh" --user'))
        restore = re.search(r"^case \$was in .*$", read(CAP), re.M).group(0)
        share = os.path.join(self.d, "share")
        for level, after in (("off", "untouched\n"), ("low", "low\n")):
            with open(share, "w") as f:
                f.write("untouched\n")
            prog = "set -eu\nchown() { :; }\nOWNER=x was=%s\n%s" % (level, restore.replace("/Users/Shared/rdocker/share", share))
            subprocess.run(["/bin/sh", "-c", prog], check=True)
            self.assertEqual(read(share), after)


class Uninstall(Case):
    UUID = "11111111-2222-3333-4444-555555555555"
    OURS = ["/Library/LaunchDaemons/com.rdocker.%s.plist" % n for n in ("sshd", "worker", "doctor", "power", "runs-public", "rrmount")] + [
        "/etc/ssh/sshd_config.d/100-rdocker-deny-rd.conf", "/etc/ssh/rdocker/sshd_config", "/etc/ssh/rdocker/ssh_host_ed25519_key",
        "/usr/local/bin/rdocker-share", "/usr/local/libexec/rd-worker-mac", "/usr/local/libexec/rd-confined", "/usr/local/libexec/rd-reporter-start",
        "/usr/local/libexec/rdocker-uninstall", "/var/db/rdocker-disablesleep", "/Users/Shared/rdocker/share",
        "/Users/Shared/rdocker-runs/runs.log", "/Users/rd/.ssh/authorized_keys"]
    THEIRS = ["/Library/LaunchDaemons/com.other.plist", "/etc/ssh/sshd_config", "/etc/ssh/sshd_config.d/100-macos.conf",
              "/usr/local/bin/tool", "/Users/someone/letter.txt", "/Users/Shared/scan.pdf"]

    def setUp(self):
        super().setUp()
        for f in self.OURS + self.THEIRS:
            self.put(f)
        self.gone = os.path.join(self.d, "user-gone")
        self.volume("rdocker-rr")
        for c in ("launchctl", "pmset", "pkill", "mount"):
            self.fake(c)
        self.fake("stat", "echo 502")
        self.fake("id", '[ ! -e "%s" ] && echo 502' % self.gone)
        self.fake("sysadminctl", ': > "%s"' % self.gone)
        self.record("user rd 502\nvolume %s\nfolder /usr/local/libexec\nfolder /usr/local/bin\n" % self.UUID)

    def record(self, text):
        self.put("/etc/rdocker/created", text)

    def volume(self, name):
        self.fake("diskutil")
        self.fake("plutil", 'cat >/dev/null; echo "%s"' % name)

    def undo(self, *args):
        return self.sh(UNINSTALL, *args, RD_UNINSTALL_ROOT=self.root)

    def changes(self):
        return [c for c in self.called() if re.match(r"launchctl bootout|pmset|pkill|sysadminctl|diskutil apfs", c)]

    def test_dry_run_names_everything_and_changes_nothing(self):
        before = self.tree()
        r = self.undo("--dry-run")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.changes(), [])
        for f in ("diskutil apfs deleteVolume " + self.UUID, "sysadminctl -deleteUser rd", "com.rdocker.sshd.plist", "/Users/rd"):
            self.assertIn(f, r.stdout)

    def test_removes_all_of_ours_and_none_of_theirs(self):
        r = self.undo()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        files = [os.path.join(b, f)[len(self.root):] for b, _, fs in os.walk(self.root) for f in fs]
        self.assertEqual(sorted(files), sorted(self.THEIRS))
        self.assertFalse(os.path.exists(os.path.join(self.root, "usr/local/libexec")))    # setup made it, empty now
        self.assertTrue(os.path.exists(os.path.join(self.root, "usr/local/bin")))         # setup made it, used by others
        done = self.changes()
        self.assertEqual(done[0], "launchctl bootout system/com.rdocker.worker")
        self.assertIn("pmset -a disablesleep 0", done)
        self.assertEqual(done[-2:], ["diskutil apfs deleteVolume " + self.UUID, "sysadminctl -deleteUser rd"])

    def test_without_the_record_user_and_volume_stay(self):
        self.record("")
        r = self.undo()
        self.assertEqual(r.returncode, 1)
        self.assertFalse([c for c in self.changes() if "delete" in c or "pkill" in c])
        self.assertIn("LEFT IN PLACE: user rd", r.stdout)
        for kept in ("Users/rd/.ssh/authorized_keys", "etc/ssh/sshd_config.d/100-rdocker-deny-rd.conf", "etc/rdocker/created"):
            self.assertTrue(os.path.exists(os.path.join(self.root, kept)), kept)

    def test_a_volume_or_user_that_is_no_longer_ours_stays(self):
        self.volume("Photos")
        self.record("user rd 777\nvolume %s\n" % self.UUID)
        self.undo()
        self.assertFalse([c for c in self.changes() if "delete" in c or "pkill" in c])

    def test_a_refused_user_delete_is_said_and_can_be_run_again(self):
        self.fake("sysadminctl")
        r = self.undo()
        self.assertEqual(r.returncode, 1)
        self.assertIn("macOS refused to delete it", r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.root, "usr/local/libexec/rdocker-uninstall")))
        self.fake("sysadminctl", ': > "%s"' % self.gone)
        self.assertEqual(self.undo().returncode, 0)

    def test_every_volume_and_the_newest_user_record_count(self):
        other = self.UUID.replace("1", "9")
        self.record("user rd 777\nvolume %s\nvolume %s\nuser rd new\nuser rd 502\n" % (self.UUID, other))
        self.assertEqual(self.undo().returncode, 0)
        for want in (self.UUID, other):
            self.assertIn("diskutil apfs deleteVolume " + want, self.changes())
        self.assertIn("pkill -KILL -U 502", self.changes())

    def test_an_install_cut_short_right_after_the_user_was_made(self):
        self.record("user rd new\n")
        self.fake("diskutil", "exit 1")                          # no volume yet
        for name, code in (("Rita Diaz", 1), ("rdocker worker", 0)):
            self.fake("dscl", "echo 'RealName: %s'" % name)
            self.assertEqual(self.undo().returncode, code, name)
            self.assertEqual("sysadminctl -deleteUser rd" in self.changes(), code == 0)

    def test_a_home_left_behind_goes_at_the_next_run_only_if_it_was_the_pools(self):
        open(self.gone, "w").close()
        self.fake("stat", "echo 501")
        self.assertEqual(self.undo().returncode, 1)
        self.assertTrue(os.path.exists(os.path.join(self.root, "Users/rd")))
        self.fake("stat", "echo 502")
        self.assertEqual(self.undo().returncode, 0)
        self.assertFalse(os.path.exists(os.path.join(self.root, "Users/rd")))

    def test_setup_and_the_cap_write_the_record_it_reads(self):
        self.assertLess(read(SETUP).index('made user "$RD_USER new"'), read(SETUP).index("sysadminctl -addUser"))
        self.assertIn('made user "$RD_USER $(id -u "$RD_USER")"', read(SETUP))
        self.assertIn("MADE=/etc/rdocker/created", read(SETUP))
        self.assertIn('echo "volume $(diskutil info -plist rdocker-rr', read(CAP))


class Bundle(Case):
    def test_holds_what_setup_needs_and_only_public_keys(self):
        files = bundle.contents()
        fleet = json.loads(files["fleet.json"])
        self.assertEqual(sorted(fleet), ["client_keys", "pool_node_major"])
        for k in fleet["client_keys"]:
            self.assertRegex(k, r"^ssh-ed25519 \S+$")
        tarfile.open(fileobj=io.BytesIO(bundle.pack(files))).extractall(self.d)
        r = self.sh(os.path.join(self.d, "rdocker-mac/share/setup-mac-worker.sh"), RD_SETUP_PARSE_ONLY="1")
        self.assertIn("keys=2", r.stdout, r.stderr)
        for name, text in files.items():          # every file an installer copies from the bundle is in it
            if name.startswith("share/install-"):
                for dep in re.findall(rb'"\$SRC/((?:\.\./)?[\w./-]+\.(?:sh|py|plist))"', text):
                    rel = os.path.normpath("share/" + dep.decode())
                    self.assertTrue(rel in files or "server/" + os.path.basename(rel) in files, rel)

    def test_the_reporter_comes_along_only_when_asked_for(self):
        self.assertNotIn("reporter/rd-reporter.mjs", bundle.contents())
        files = bundle.contents(reporter="minim4")
        self.assertEqual(sorted(set(files) - set(bundle.contents())), sorted(bundle.REPORTER_FILES))
        tarfile.open(fileobj=io.BytesIO(bundle.pack(files))).extractall(self.d)
        args = bundle.flags("25g", True, "minim4", "medium").split()
        r = self.sh(os.path.join(self.d, "rdocker-mac/share/setup-mac-worker.sh"), *args, RD_SETUP_PARSE_ONLY="1")
        self.assertIn("cap=25g confine=1 reporter=minim4 share=medium", r.stdout, r.stderr)
        os.unlink(os.path.join(self.d, "rdocker-mac/reporter/rd-reporter.mjs"))
        r = self.sh(os.path.join(self.d, "rdocker-mac/share/setup-mac-worker.sh"), *args, RD_SETUP_PARSE_ONLY="1")
        self.assertEqual(r.returncode, 1)

    def test_a_secret_stops_it(self):
        with self.assertRaises(SystemExit):
            bundle.reduced_fleet(json.dumps({"client_keys": ["not a public key"], "pool_node_major": 25}))
        root = os.path.join(self.d, "copy")
        for rel in bundle.FILES + ["fleet.json"]:
            os.makedirs(os.path.dirname(os.path.join(root, rel)), exist_ok=True)
            shutil.copy(os.path.join(STAGE, rel), os.path.join(root, rel))
        bundle.contents(root)
        with open(os.path.join(root, "share/mac-check.sh"), "a") as f:
            f.write("# tskey-" + "auth-abc\n")
        with self.assertRaises(SystemExit):
            bundle.contents(root)

    def test_same_files_same_bytes(self):
        self.assertEqual(bundle.pack(bundle.contents()), bundle.pack(bundle.contents()))

    def paste(self, line):
        return subprocess.run(["/bin/zsh", "-f", "-c", line], capture_output=True, text=True, timeout=30,
                              env=rdmods.child_env(self.d, PATH=self.bin + ":/usr/bin:/bin"))

    def test_the_setup_line_fetches_checks_and_runs_or_stops(self):
        data = bundle.pack(bundle.contents())
        srv = bundle.server("127.0.0.1", 0, data)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen("http://127.0.0.1:%d/" % port)
        self.fake("sudo", "echo SUDO-RAN")
        fetch = 'curl -fsS -o "$d/b.tgz" http://127.0.0.1:%d/%s' % (port, bundle.NAME)
        sha = hashlib.sha256(data).hexdigest()
        r = self.paste(bundle.paste_setup(sha, fetch, bundle.flags("40g", True)))
        self.assertIn("SUDO-RAN", r.stdout, r.stderr)
        self.assertNotIn("STOPPED", r.stdout)
        self.assertRegex(self.called()[-1], r"^sudo sh /.*/rdocker-mac/share/setup-mac-worker.sh --no-brew --no-swiftbar --disk-cap 40g --confine$")
        os.unlink(self.calls)
        for bad in (bundle.paste_setup("0" * 64, fetch, ""), bundle.paste_setup(sha, fetch.replace(bundle.NAME, "nope"), "")):
            r = self.paste(bad)
            self.assertIn("STOPPED", r.stdout)
            self.assertEqual(self.called(), [])

    def test_the_tailscale_line_installs_only_a_package_signed_by_tailscale(self):
        line = bundle.PASTE_TAILSCALE.replace("/Applications/Tailscale.app", self.d + "/none")
        for c in ("curl", "spctl", "sudo", "open", "xcode-select"):
            self.fake(c)
        self.fake("pkgutil", "echo '1. Developer ID Installer: Tailscale Inc. (W5364U7YZB)'")
        r = self.paste(line)
        self.assertIn("DONE", r.stdout, r.stderr)
        self.assertTrue(any(c.startswith("sudo installer -pkg") for c in self.called()))
        for tool, body in (("pkgutil", "echo 'Developer ID Installer: Somebody Else'"), ("spctl", "exit 3")):
            os.unlink(self.calls)
            self.fake(tool, body)
            r = self.paste(line)
            self.assertIn("STOPPED", r.stdout)
            self.assertFalse([c for c in self.called() if c.startswith(("sudo", "open"))])

    @unittest.skipUnless(os.path.exists("/usr/bin/sw_vers"), "macOS only")
    def test_the_check_line_answers_without_root_changes_or_names(self):
        self.fake("sudo", "echo SUDO-RAN")
        self.fake("tmutil", """case $1 in destinationinfo) echo "Name : Rita Disk"; echo "ID : 1" ;;
          latestbackup) echo "/Volumes/Rita Disk/Backups.backupdb/Rita Mac/2026-12-20-101112" ;; esac""")
        r = subprocess.run(["/bin/zsh", "-f", "-c", bundle.PASTE_CHECK], capture_output=True, text=True, timeout=30, cwd=self.d,
                           env=rdmods.child_env(self.d, PATH=self.bin + ":/usr/bin:/bin:/usr/sbin:/sbin"))
        self.assertEqual(r.stderr, "")
        for want in ("chip: Apple", " GB\n", "macOS: ", "FileVault is ", "backup set up: 1\n", "last backup: 2026-12-20-101112\n",
                     "Tailscale: ", "admin: ", "sleep: ", "DONE, nothing was changed"):
            self.assertIn(want, r.stdout)
        self.assertNotIn("Rita", r.stdout)
        self.assertEqual([c.split()[:2] for c in self.called()], [["tmutil", "destinationinfo"], ["tmutil", "latestbackup"]])
        self.assertNotRegex(bundle.PASTE_CHECK.replace(">/dev/null", "").replace("2>&1", ""), r">|\b(sudo|rm|mv|tee|defaults|launchctl|curl)\b")

    def test_lines_survive_a_paste(self):
        for line in (bundle.PASTE_CHECK, bundle.PASTE_TAILSCALE, bundle.paste_setup("0" * 64, "x" * 90, bundle.flags("40g", True, "some-fleet-name", "medium")), bundle.UNDO):
            self.assertRegex(line, r"^[ -~]+$")            # one line of plain characters
            self.assertNotRegex(line, r"[!#`]")            # history, a comment, an old-style command
            self.assertLess(len(line), 1024)


class Refresh(Case):
    """refresh-mac-worker.sh for real against a temp root: fake launchctl, no root, no service of this machine."""

    PROGRAMS = {"usr/local/bin/rdocker-share": "share/rdocker-share.sh", "usr/local/libexec/rdocker-share": "share/rdocker-share.sh",
                "usr/local/libexec/rd-tune": "server/rd-tune.sh", "usr/local/libexec/rd-doctor": "server/rd-doctor.sh",
                "usr/local/libexec/rd-worker-mac": "share/rd-worker-mac.sh", "usr/local/libexec/rd-power-mac": "share/rd-power-mac.sh",
                "usr/local/libexec/rd-runs-public.py": "share/rd-runs-public.py"}

    def setUp(self):
        super().setUp()
        for d in ("Library/LaunchDaemons", "usr/local/bin", "usr/local/libexec"):
            os.makedirs(os.path.join(self.root, d))
        self.fake("id", "echo 0")
        self.fake("dscl", 'echo "NFSHomeDirectory: /Users/rd"')
        self.fake("find")
        self.fake("caffeinate")
        self.fake("launchctl", "exit 0")
        self.fake("install", 'for a; do from=$to to=$a; done; cp "$from" "$to.part" && chmod 755 "$to.part" && mv "$to.part" "$to"')
        self.reports()

    def reports(self, ago_s=-3):
        ts = int(time.time()) - ago_s
        self.put("Users/Shared/rdocker/status", "jobs=10\nts=%d\n" % ts)
        self.put("Users/Shared/rdocker-runs/wait", "waiting=2\nage_s=5\nts=%d\n" % ts)
        self.put("Users/rd/rr/state/doctor.json", '{"v":1,"os":"darwin","ts":%d,"last_action":""}\n' % ts)

    def refresh(self, wait_s=20):
        if os.path.exists(self.calls):
            os.unlink(self.calls)
        r = self.sh(os.path.join(SHARE, "refresh-mac-worker.sh"), RD_REFRESH_PATH=self.bin + ":/usr/bin:/bin",
                    RD_REFRESH_ROOT=self.root, RD_REFRESH_WAIT_S=str(wait_s))
        self.services = [c for c in self.called() if c.startswith("launchctl ") and not c.startswith("launchctl print")]
        return r

    def installed(self):
        return {rel: read(os.path.join(self.root, rel)) for rel in self.PROGRAMS}

    def test_updates_what_differs_then_a_second_run_touches_nothing(self):
        r = self.refresh()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertRegex(r.stdout, r"OK: .*\(11 replaced\)\. No job was stopped\.\n$")
        self.assertEqual(self.installed(), {rel: read(os.path.join(STAGE, src)) for rel, src in self.PROGRAMS.items()})
        r = self.refresh()
        self.assertRegex(r.stdout, r"^OK: .*\(0 replaced\)", r.stderr)
        self.assertEqual(self.services, [])

    def test_a_changed_program_restarts_only_its_own_service_without_unloading_it(self):
        self.refresh()
        self.put("usr/local/libexec/rd-worker-mac", "old\n", 0o755)
        self.put("usr/local/libexec/rd-tune", "old\n", 0o755)
        r = self.refresh()
        self.assertIn("(2 replaced)", r.stdout, r.stderr)
        self.assertEqual(self.services, ["launchctl kickstart -k system/com.rdocker.worker"])

    def test_never_touches_the_way_in_or_the_machine(self):
        self.refresh()
        self.assertFalse([c for c in self.services if "sshd" in c], self.services)
        self.assertNotRegex(read(os.path.join(SHARE, "refresh-mac-worker.sh")), r"\b(shutdown|reboot|halt|pkill|killall|systemsetup|pmset)\b")

    def test_a_service_that_stays_silent_puts_the_old_files_back(self):
        self.refresh()
        self.put("usr/local/libexec/rd-worker-mac", "old\n", 0o755)
        self.reports(ago_s=60)
        r = self.refresh(wait_s=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAILED: the worker service did not report", r.stdout)
        self.assertNotIn("OK:", r.stdout)
        self.assertEqual(self.installed()["usr/local/libexec/rd-worker-mac"], "old\n")
        self.assertEqual(self.services, ["launchctl kickstart -k system/com.rdocker.worker"] * 2)

    def test_a_mac_that_is_no_worker_is_left_alone(self):
        self.fake("launchctl", "exit 1")
        before = self.tree()
        r = self.refresh()
        self.assertEqual((r.returncode, self.tree()), (1, before))
        self.assertIn("nothing was changed", r.stdout)

    def test_the_line_runs_only_the_checked_bundle(self):
        data = bundle.pack(bundle.contents())
        staged = os.path.join(self.d, bundle.NAME)
        with open(staged, "wb") as f:
            f.write(data)
        self.fake("sudo", "echo SUDO-RAN")
        for sha, ran in ((hashlib.sha256(data).hexdigest(), True), ("0" * 64, False)):
            line = bundle.paste_refresh(sha)
            self.assertRegex(line, r"^[ -~]+$")
            self.assertNotRegex(line, r"[!#`]")
            r = subprocess.run(["/bin/zsh", "-f", "-c", line.replace(bundle.STAGED, staged)], capture_output=True, text=True,
                               timeout=30, env=rdmods.child_env(self.d, PATH=self.bin + ":/usr/bin:/bin"))
            self.assertEqual(("SUDO-RAN" in r.stdout, "FAILED" in r.stdout), (ran, not ran), r.stderr)


if __name__ == "__main__":
    unittest.main()
