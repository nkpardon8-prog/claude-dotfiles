"""Adding a Mac to the pool and taking it off again: share/mac-bundle.py, mac-check.sh, rd-confined.sh,
uninstall-mac-worker.sh and the new options of setup-mac-worker.sh. Nothing here needs root or touches this
machine: commands that change a Mac are fakes, and the scripts look under a temp folder. The sandbox of
rd-confined.sh is the real one."""
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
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
        for change in ("/usr/bin/install ", "/bin/chmod ", "-addUser", "launchctl bootstrap", "rd-disk-cap-mac.sh\" \"$CAP\""):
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


class SetupOptions(Case):
    def parse(self, *args):
        return self.sh(SETUP, *args, RD_SETUP_PARSE_ONLY="1")

    def test_options(self):
        r = self.parse("--no-brew", "--no-swiftbar", "--disk-cap", "40g", "--confine")
        self.assertIn("swiftbar=0 brew=0 cap=40g confine=1 ", r.stdout)
        for bad in (["--disk-cap", "40"], ["--disk-cap", "g"], ["--disk-cap", "4g0g"], ["--disk-cap", "0g"], ["--confine"],
                    ["--confine", "--docker", "--disk-cap", "40g"], ["--user", "bob", "--disk-cap", "40g"]):
            self.assertEqual(self.parse(*bad).returncode, 1, bad)

    def test_the_cap_comes_before_the_daemons_and_leaves_sharing_as_it_was(self):
        t = read(SETUP)
        self.assertLess(t.index('sh "$SRC/rd-disk-cap-mac.sh" "$CAP"'), t.index('sh "$SRC/install-worker-mac.sh" --user'))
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
        "/usr/local/bin/rdocker-share", "/usr/local/libexec/rd-worker-mac", "/usr/local/libexec/rd-confined",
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

    def test_setup_and_the_cap_write_the_record_it_reads(self):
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
        for line in (bundle.PASTE_CHECK, bundle.PASTE_TAILSCALE, bundle.paste_setup("0" * 64, "x" * 90, bundle.flags("40g", True)), bundle.UNDO):
            self.assertRegex(line, r"^[ -~]+$")            # one line of plain characters
            self.assertNotRegex(line, r"[!#`]")            # history, a comment, an old-style command
            self.assertLess(len(line), 1024)


if __name__ == "__main__":
    unittest.main()
