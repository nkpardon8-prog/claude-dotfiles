"""server/provision-linux.sh + rd-tune.sh: syntax, shellcheck (when installed), recipe static checks, and
rd-tune's slot cap / prune / bench run for real against fake /proc, hwmon and node (never provisions anything)."""
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

import rdmods
from rdmods import STAGE

SERVER = os.path.join(STAGE, "server")
PROV = os.path.join(SERVER, "provision-linux.sh")
TUNE = os.path.join(SERVER, "rd-tune.sh")


def read(p):
    with open(p) as f:
        return f.read()


class Static(unittest.TestCase):
    def test_bash_syntax(self):
        for p in (PROV, TUNE, RESIL, NETCHECK, VERIFY, HARDEN, DOCKER_USER):
            r = subprocess.run(["/bin/bash", "-n", p], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_shellcheck_when_available(self):
        sc = shutil.which("shellcheck", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
        if not sc:
            self.skipTest("shellcheck not installed")
        r = subprocess.run([sc, "-S", "warning", PROV, TUNE, RESIL, NETCHECK, VERIFY, HARDEN, DOCKER_USER], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_recipe_is_all_there(self):
        s = read(PROV)
        for needle in ('"ip": "127.0.0.1"', '"containerd-snapshotter": false', '"max-size": "10m"',
                       '"max-file": "3"', '"defaultKeepStorage": "1GB"', "SystemMaxUse=50M", "makestep 0.05 -1",
                       "ListenAddress $TS_IP", "ListenAddress 127.0.0.1", "RequiresMountsFor=/var/lib/docker",
                       "ext4 loop,defaults,nofail", "set-default multi-user.target", "vm.swappiness = 10",
                       "node@25 pnpm@9", "visudo -cf", "start docker", "restart docker", "--vacuum-size=*",
                       "fstrim", "NOPASSWD", "PermitRootLogin no", "ssh.socket", "rd-tune.timer"):
            self.assertIn(needle, s)

    def test_mac_hardware_gets_a_temperature_driven_fan(self):
        s = read(PROV)
        gate = s.index("if [ -d /sys/devices/platform/applesmc.768 ] || ls -d /sys/bus/acpi/drivers/applesmc")
        block = s[gate:s.index("\nfi\n", gate)]
        for needle in ("apt-get install -y -qq mbpfan", "/etc/mbpfan.conf", "low_temp = 50", "max_temp = 72", "is-active --quiet mbpfan",
                       "systemctl enable --now mbpfan"):
            self.assertIn(needle, block)
        self.assertEqual(s.count("mbpfan.conf"), 1)   # only inside the applesmc gate

    def test_wsl_isolation_cuts_windows_drive_and_interop(self):
        # B8: on the OpenDental laptop C: holds patient data, and interop gives `wsl.exe -u root`.
        s = read(PROV)
        i = s.index('if [ "$IS_WSL" = 1 ]; then\n  say "wsl isolation')
        block = s[i:s.index("\nfi\n", i)]
        for need in ('("automount", "enabled", "false")', '("interop", "enabled", "false")',
                     "umount", "WSLInterop"):
            self.assertIn(need, block)
        self.assertLess(i, s.index("# 1. packages"))

    def test_idempotent_and_non_destructive(self):
        s = read(PROV)
        self.assertIn("set -euo pipefail", s)
        self.assertIn("cmp -s", s)                       # files are rewritten only when different
        self.assertNotRegex(s, r"rm -rf /(\s|$)")
        self.assertLess(s.index("blkid"), s.index("mkfs.ext4"))
        self.assertLess(s.index("# 4. capped Docker data disk"), s.index("# 5. docker-ce"))   # disk before docker
        self.assertNotIn("rm -rf /var/lib/docker", s)    # old data is kept, never deleted

    def test_bad_args_fail_before_touching_anything(self):
        for args in ([], ["--ts-ip", "not-an-ip"], ["--ts-ip", "100.1.2.3", "--user", "Bad User"],
                     ["--ts-ip", "100.1.2.3", "--port", "99999"], ["--ts-ip", "100.1.2.3", "--bogus"]):
            r = subprocess.run(["/bin/bash", PROV, "--dry-run"] + args, capture_output=True, text=True,
                               env=rdmods.child_env(rdmods.TEST_HOME))
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("provision:", r.stderr)


HARDEN = os.path.join(SERVER, "rd-harden.sh")
DOCKER_USER = os.path.join(SERVER, "rd-docker-user.sh")
RESIL = os.path.join(SERVER, "rd-resilience.sh")
NETCHECK = os.path.join(SERVER, "rd-netcheck.sh")
VERIFY = os.path.join(SERVER, "rd-verify.sh")


class Resilience(unittest.TestCase):
    """rd-resilience.sh --root: each generated piece is checked in the file it produces."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rdk-resil-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        os.makedirs(self.root)

    def apply(self, *args, product="OptiPlex 7040", src=SERVER):
        r = subprocess.run(["/bin/bash", RESIL, "--root", self.root, "--src", src, "--codename", "noble"] + list(args),
                           capture_output=True, text=True, timeout=60,
                           env=rdmods.child_env(self.tmp, RD_DMI_PRODUCT=product))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def f(self, rel):
        return read(os.path.join(self.root, rel.lstrip("/")))

    def test_sleep_masked_and_lid_idle_ignored(self):
        self.apply()
        log = self.f("systemctl.log")
        self.assertIn("systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target", log)
        conf = self.f("/etc/systemd/logind.conf.d/50-rdocker.conf")
        for k in ("HandleLidSwitch=ignore", "IdleAction=ignore", "HandleLidSwitchExternalPower=ignore"):
            self.assertIn(k, conf)

    def test_boot_enable_and_restart_forever(self):
        self.apply()
        self.assertIn("systemctl enable ssh tailscaled docker chrony rd-tune.timer rd-netcheck.timer", self.f("systemctl.log"))
        for u in ("ssh", "tailscaled", "docker", "chrony"):
            d = self.f("/etc/systemd/system/%s.service.d/10-rdocker-restart.conf" % u)
            for k in ("Restart=always", "RestartSec=5", "StartLimitIntervalSec=0"):
                self.assertIn(k, d)
            self.assertLess(d.index("[Unit]"), d.index("StartLimitIntervalSec"))     # StartLimit* belong to [Unit]
            self.assertLess(d.index("StartLimitIntervalSec"), d.index("[Service]"))

    def test_reporter_user_unit_restart_and_enable_when_shipped(self):
        src = os.path.join(self.tmp, "src")
        shutil.copytree(SERVER, src)
        os.makedirs(os.path.join(src, "reporter", "units"))
        with open(os.path.join(src, "reporter", "units", "rd-reporter.service"), "w") as f:
            f.write("[Service]\nExecStart=/bin/true\n")
        with open(os.path.join(src, "reporter", "rd-reporter.mjs"), "w") as f:
            f.write("// reporter\n")
        self.apply(src=src)
        self.assertEqual(self.f("/home/rd/.local/share/rdocker/reporter/rd-reporter.mjs"), "// reporter\n")  # the unit's ExecStart
        d = self.f("/home/rd/.config/systemd/user/rd-reporter.service.d/10-rdocker-restart.conf")
        self.assertIn("Restart=always", d)
        self.assertIn("systemctl --user enable rd-reporter.service", self.f("systemctl.log"))
        w = os.path.join(self.root, "home/rd/.config/systemd/user/default.target.wants/rd-reporter.service")
        self.assertEqual(os.readlink(w), "../rd-reporter.service")   # enabled offline too, no running manager needed

    def test_power_sampler_installed_and_enabled_not_on_wsl(self):
        self.apply()
        self.assertIn("ExecStart=/usr/local/bin/rd-power", self.f("/etc/systemd/system/rd-power.service"))
        self.assertTrue(os.access(os.path.join(self.root, "usr/local/bin/rd-power"), os.X_OK))
        self.assertIn("enable rd-power.service", self.f("systemctl.log"))

    def test_power_sampler_publishes_coarse_watts(self):
        d = tempfile.mkdtemp()
        cap = os.path.join(d, "rapl"); os.makedirs(cap)
        with open(os.path.join(cap, "max_energy_range_uj"), "w") as f: f.write("262143328850\n")
        with open(os.path.join(cap, "energy_uj"), "w") as f: f.write("1000000\n")
        out = os.path.join(d, "run", "power")
        env = rdmods.child_env(rdmods.TEST_HOME, RD_POWERCAP=cap, RD_POWER_OUT=out, RD_POWER_INTERVAL="1", RD_POWER_ONCE="1")
        p = subprocess.Popen(["/bin/bash", os.path.join(SERVER, "rd-power.sh")], env=env)
        time.sleep(0.3)
        with open(os.path.join(cap, "energy_uj"), "w") as f: f.write("31000000\n")   # +30 J
        self.assertEqual(p.wait(timeout=10), 0)
        w, ts = open(out).read().split()
        self.assertTrue(15 <= float(w) <= 40, w)                                   # ~30 J over ~1 s
        self.assertLess(abs(int(ts) - time.time()), 5)
        self.assertEqual(oct(os.stat(out).st_mode & 0o777), "0o644")
        shutil.rmtree(d)

    def test_archive_timer_only_on_home(self):
        self.apply()
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/systemd/system/rd-archive.timer")))
        shutil.rmtree(self.root); os.makedirs(self.root)
        self.apply("--home")
        self.assertIn("OnCalendar=*-*-* 00:20:00 UTC", self.f("/etc/systemd/system/rd-archive.timer"))
        self.assertIn("User=rd", self.f("/etc/systemd/system/rd-archive.service"))
        self.assertIn("enable rd-archive.timer", self.f("systemctl.log"))

    def test_archive_fetches_missing_days_and_skips_saved_ones(self):
        d = tempfile.mkdtemp()
        cfg = os.path.join(d, "cfg"); os.makedirs(cfg)
        with open(os.path.join(cfg, "archive-token"), "w") as f: f.write("tok\n")
        with open(os.path.join(cfg, "reporter.json"), "w") as f: f.write('{"url": "wss://fleet.example.dev/ingest"}')
        calls = os.path.join(d, "calls")
        fake = os.path.join(d, "curl")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\nfor a; do last=$a; done\necho "$last" >> %s\nprintf \'{"day":"x","buckets":[{"ts":1}]}\'\n' % calls)
        os.chmod(fake, 0o755)
        out = os.path.join(d, "arch")
        env = rdmods.child_env(rdmods.TEST_HOME, RD_ARCHIVE_CFG=cfg, RD_ARCHIVE_DIR=out, RD_ARCHIVE_CURL=fake, RD_ARCHIVE_DAYS="3")
        script = os.path.join(SERVER, "rd-archive.sh")
        r = subprocess.run(["/bin/bash", script], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        urls = open(calls).read().split()
        self.assertEqual(len(urls), 3)
        self.assertTrue(all(u.startswith("https://fleet.example.dev/api/archive?day=") for u in urls), urls)
        files = [os.path.join(dp, n) for dp, _, ns in os.walk(out) for n in ns]
        self.assertEqual(len(files), 3)
        self.assertTrue(all(f.endswith(".json.gz") for f in files))
        subprocess.run(["/bin/bash", script], env=env, capture_output=True, timeout=30)   # second run: all saved
        self.assertEqual(len(open(calls).read().split()), 3)
        # an empty day (pruned before it was fetched) is retried, not frozen
        import gzip
        with gzip.open(files[0], "wt") as g: g.write('{"day":"x","buckets":[]}')
        subprocess.run(["/bin/bash", script], env=env, capture_output=True, timeout=30)
        self.assertEqual(len(open(calls).read().split()), 4)
        shutil.rmtree(d)

    def test_archive_without_token_is_a_quiet_noop(self):
        d = tempfile.mkdtemp()
        env = rdmods.child_env(rdmods.TEST_HOME, RD_ARCHIVE_CFG=d, RD_ARCHIVE_DIR=os.path.join(d, "a"))
        r = subprocess.run(["/bin/bash", os.path.join(SERVER, "rd-archive.sh")], env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0)
        self.assertIn("no ", r.stdout)
        shutil.rmtree(d)

    def test_power_sampler_exits_quietly_without_rapl(self):
        env = rdmods.child_env(rdmods.TEST_HOME, RD_POWERCAP="/nonexistent/rapl")
        r = subprocess.run(["/bin/bash", os.path.join(SERVER, "rd-power.sh")], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0)
        self.assertIn("no RAPL", r.stdout)

    def test_watchdog_and_panic(self):
        self.apply()
        w = self.f("/etc/systemd/system.conf.d/50-rdocker-watchdog.conf")
        self.assertIn("RuntimeWatchdogSec=30s", w)
        self.assertIn("RebootWatchdogSec=2min", w)
        p = self.f("/etc/sysctl.d/91-rdocker-panic.conf")
        self.assertIn("kernel.panic = 10", p)
        self.assertIn("kernel.panic_on_oops = 1", p)

    def test_macmini_gets_setpci_unit_other_hardware_gets_a_note(self):
        out = self.apply(product="Macmini5,1")
        u = self.f("/etc/systemd/system/rd-ac-poweron.service")
        self.assertIn("ExecStart=/usr/bin/setpci -s 00:1f.0 0xa4.b=0:1", u)
        self.assertIn("Type=oneshot", u)
        self.assertIn("enable rd-ac-poweron.service", self.f("systemctl.log"))
        self.assertNotIn("After Power Loss", out)
        shutil.rmtree(self.root)
        os.makedirs(self.root)
        out = self.apply(product="HP ProDesk 600 G2 SFF")
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/systemd/system/rd-ac-poweron.service")))
        self.assertIn("After Power Loss = On", out)
        self.assertIn("F10 -> Advanced -> Power-On Options", out)

    def test_macmini_2012_gets_setpci_unit_too(self):
        self.apply(product="Macmini6,1")
        u = self.f("/etc/systemd/system/rd-ac-poweron.service")
        self.assertIn("ExecStart=/usr/bin/setpci -s 00:1f.0 0xa4.b=0:1", u)
        self.assertIn("enable rd-ac-poweron.service", self.f("systemctl.log"))

    def test_unattended_security_only_and_never_restarts_by_itself(self):
        self.apply()
        u = self.f("/etc/apt/apt.conf.d/52rdocker-unattended")
        self.assertIn("#clear Unattended-Upgrade::Allowed-Origins;", u)
        self.assertIn('"Ubuntu:noble-security"', u)
        self.assertNotIn("-updates", u)
        self.assertIn('Automatic-Reboot "false"', u)
        self.assertNotIn("Automatic-Reboot-Time", u)
        self.assertIn('Unattended-Upgrade "1"', self.f("/etc/apt/apt.conf.d/20auto-upgrades"))

    def test_debian_origin(self):
        self.apply("--distro", "debian", "--codename", "bookworm")
        self.assertIn("codename=bookworm-security", self.f("/etc/apt/apt.conf.d/52rdocker-unattended"))

    def test_wsl_skips_hardware_pieces(self):
        self.apply("--wsl", "1")
        for rel in ("etc/systemd/system.conf.d/50-rdocker-watchdog.conf", "etc/sysctl.d/91-rdocker-panic.conf",
                    "etc/apt/apt.conf.d/52rdocker-unattended", "etc/systemd/system/rd-power.service"):
            self.assertFalse(os.path.exists(os.path.join(self.root, rel)), rel)
        self.assertIn("mask sleep.target", self.f("systemctl.log"))      # sleep is still masked

    def test_idempotent(self):
        self.apply()
        snap = {os.path.join(d, n): read(os.path.join(d, n)) for d, _, ns_ in os.walk(self.root) for n in ns_
                if n != "systemctl.log" and not os.path.islink(os.path.join(d, n))}
        self.apply()
        again = {k: read(k) for k in snap}
        self.assertEqual(snap, again)

    def test_docker_live_restore_only_on_home(self):
        s = read(PROV)
        self.assertIn('"live-restore": true', s)
        self.assertIn('[ "$IS_HOME" = 1 ] && LIVE_RESTORE', s)
        self.assertIn("rd-resilience.sh", s)
        self.assertIn("/usr/local/bin/rd-verify", s)


KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIMfsnnvUSjDFvrdiCqyxmCSA6eS7V5W+PMm162+cmLKW test@x"


class Harden(unittest.TestCase):
    """rd-harden.sh --root: sshd lock-down (with lock-out guard + rollback), ufw, docker socket, services, secret."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rdk-hard-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "root")
        self.keys = os.path.join(self.tmp, "keys")
        with open(self.keys, "w") as f:
            f.write(KEY + "\n")

    def authorize(self, user, key=KEY):
        d = os.path.join(self.root, "home", user, ".ssh")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "authorized_keys"), "w") as f:
            f.write(key + "\n")

    def harden(self, *args, rc=0, **env):
        r = subprocess.run(["/bin/bash", HARDEN, "--root", self.root, "--keys", self.keys, "--user", "rd",
                            "--admin-user", "omid"] + list(args), capture_output=True, text=True, timeout=60,
                           env=rdmods.child_env(self.tmp, **env))
        self.assertEqual(r.returncode, rc, r.stderr)
        return r

    def f(self, rel):
        return read(os.path.join(self.root, rel))

    CONF = "etc/ssh/sshd_config.d/05-rdocker-hardening.conf"

    def test_sshd_global_key_only(self):
        self.authorize("rd")
        self.authorize("omid")
        self.harden()
        c = self.f(self.CONF)
        for line in ("PasswordAuthentication no", "KbdInteractiveAuthentication no", "PermitRootLogin no",
                     "AuthenticationMethods publickey", "MaxAuthTries 3", "LoginGraceTime 20", "X11Forwarding no",
                     "AllowAgentForwarding no", "AllowUsers rd omid"):
            self.assertIn(line + "\n", c)
        self.assertNotIn("Match", c)                           # global, not just `Match User rd`
        self.assertIn("systemctl reload ssh", self.f("cmds.log"))

    def test_no_lockout_when_admin_has_no_client_key(self):
        self.authorize("rd")
        self.authorize("omid", "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKeyOtherKeyOtherKeyOtherKey0000000 other")
        r = self.harden()
        self.assertFalse(os.path.exists(os.path.join(self.root, self.CONF)))
        self.assertIn("lock us out", r.stderr.replace("would lock us out", "lock us out"))
        self.assertNotIn("systemctl reload ssh", self.f("cmds.log"))

    def test_sshd_t_failure_rolls_back_and_never_reloads(self):
        self.authorize("rd")
        self.authorize("omid")
        bad = os.path.join(self.tmp, "sshd-bad")
        with open(bad, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(bad, 0o755)
        r = self.harden(rc=1, RD_SSHD=bad)
        self.assertIn("rolled back", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.root, self.CONF)))
        self.assertNotIn("reload ssh", self.f("cmds.log") if os.path.exists(os.path.join(self.root, "cmds.log")) else "")
        # a previous good config comes back
        os.makedirs(os.path.dirname(os.path.join(self.root, self.CONF)), exist_ok=True)
        with open(os.path.join(self.root, self.CONF), "w") as f:
            f.write("PasswordAuthentication no\n")
        self.harden(rc=1, RD_SSHD=bad)
        self.assertEqual(self.f(self.CONF), "PasswordAuthentication no\n")

    def test_idempotent_reloads_once(self):
        self.authorize("rd")
        self.authorize("omid")
        self.harden()
        self.harden()
        self.assertEqual(self.f("cmds.log").count("systemctl reload ssh"), 1)

    def test_ufw_rules(self):
        self.authorize("rd")
        self.authorize("omid")
        self.harden("--port", "2222")
        cmds = self.f("cmds.log").splitlines()
        want = ["ufw default deny incoming", "ufw default allow outgoing",
                "ufw allow in on tailscale0 to any port 2222 proto tcp",
                "ufw allow in on tailscale0 to any port 22 proto tcp", "ufw allow 41641/udp", "ufw --force enable"]
        idx = [cmds.index(w) for w in want]
        self.assertEqual(idx, sorted(idx))
        self.assertEqual([c for c in cmds if c.startswith("ufw allow") and "tailscale0" not in c], ["ufw allow 41641/udp"])

    def test_wsl_skips_ufw_only(self):
        self.authorize("rd")
        self.authorize("omid")
        r = self.harden("--wsl", "1")
        self.assertNotIn("ufw", self.f("cmds.log"))
        self.assertIn("Hyper-V", r.stdout)
        self.assertIn("gpasswd -M rd docker", self.f("cmds.log"))

    def test_docker_socket_group_and_dropin(self):
        self.harden()
        self.assertIn("gpasswd -M rd docker", self.f("cmds.log"))
        d = self.f("etc/systemd/system/docker.socket.d/10-rdocker.conf")
        self.assertIn("SocketMode=0660", d)
        self.assertIn("SocketGroup=docker", d)

    def test_unneeded_services_disabled(self):
        self.harden()
        log = self.f("cmds.log")
        for u in ("avahi-daemon.socket", "avahi-daemon.service", "cups.service", "cups-browsed.service", "rpcbind.service", "rpcbind.socket"):
            self.assertIn("systemctl disable --now " + u, log)

    def test_reporter_secret_gets_0600(self):
        p = os.path.join(self.root, "home", "rd", ".config", "rdocker")
        os.makedirs(p)
        with open(os.path.join(p, "reporter.json"), "w") as f:
            f.write("{}")
        os.chmod(os.path.join(p, "reporter.json"), 0o644)
        self.harden()
        self.assertEqual(os.stat(os.path.join(p, "reporter.json")).st_mode & 0o777, 0o600)

    def test_docker_user_chain_order_and_rebuild(self):
        log = os.path.join(self.tmp, "ipt.log")
        ipt = os.path.join(self.tmp, "iptables")
        with open(ipt, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s"\n' % log)
        os.chmod(ipt, 0o755)
        for _ in range(2):
            subprocess.run(["/bin/bash", DOCKER_USER], check=True, env=rdmods.child_env(self.tmp, RD_IPTABLES=ipt))
        rules = read(log).splitlines()
        one = rules[:len(rules) // 2]
        self.assertEqual(rules, one * 2)                                   # same result every run
        self.assertEqual(one[1], "-F DOCKER-USER")
        self.assertIn("-A DOCKER-USER -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN", one)
        for i in ("lo", "tailscale0", "docker+", "br-+"):
            self.assertIn("-A DOCKER-USER -i %s -j RETURN" % i, one)
        self.assertEqual(one[-1], "-A DOCKER-USER -j DROP")                # DROP last: LAN/physical never gets in
        self.assertIn("ExecStart=/usr/local/bin/rd-docker-user", read(os.path.join(SERVER, "rd-docker-user.service")))

    def test_provision_wires_harden_after_keys_and_never_enables_tcp_docker(self):
        s = read(PROV)
        self.assertLess(s.index("authorize_keys \"$RD_USER\""), s.index("rd-harden.sh"))
        self.assertIn('authorize_keys "$ADMIN_USER"', s)
        self.assertIn("$SSHD -T", s)
        self.assertIn('"ip": "127.0.0.1"', s)
        self.assertNotIn("tcp://", s)


UNPROV = os.path.join(SERVER, "unprovision-linux.sh")
RRFS = os.path.join(SERVER, "rd-rrfs.sh")


class Unprovision(unittest.TestCase):
    """server/unprovision-linux.sh: syntax, shellcheck, the safety rules, and parity with what provision writes
    (a file provision starts writing that unprovision does not name would be left on a friend's box, silently)."""

    def test_bash_syntax_and_shellcheck(self):
        r = subprocess.run(["/bin/bash", "-n", UNPROV], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        sc = shutil.which("shellcheck", path="/opt/homebrew/bin:/usr/local/bin:/usr/bin")
        if sc:
            r = subprocess.run([sc, "-S", "warning", UNPROV], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)

    def test_bad_args_and_dry_run_without_root_fail_or_change_nothing(self):
        for args in (["--bogus"], ["--user", "Bad User"], ["--keys", "/nonexistent"]):
            r = subprocess.run(["/bin/bash", UNPROV, "--dry-run"] + args, capture_output=True, text=True,
                               env=rdmods.child_env(rdmods.TEST_HOME))
            self.assertEqual(r.returncode, 1, args)
            self.assertIn("unprovision:", r.stderr)

    def test_every_file_provision_writes_is_taken_back(self):
        u = read(UNPROV)
        units, tools = u[u.index('UNITS="'):u.index('"', u.index('UNITS="') + 7)], u[u.index('TOOLS="'):u.index('"', u.index('TOOLS="') + 7)]
        written = set()
        for p in (PROV, RESIL, HARDEN):
            written |= set(re.findall(r"^\s*(?:put_file|put) (/[^ ]+)", read(p), re.M))
        self.assertGreater(len(written), 25)
        for path in sorted(written):
            if "$1" in path or path.startswith("/etc/rdocker/"):     # restart drop-ins below; /etc/rdocker goes whole
                continue
            base = os.path.basename(path)
            if path.startswith("/etc/systemd/system/") and path.count("/") == 4:
                self.assertIn(base, units, path)
            elif path == "/usr/local/bin/rd-unprovision":   # the uninstaller itself: removed last, on a full run
                self.assertIn("rm -f /usr/local/bin/rd-unprovision", u, path)
            elif path.startswith("/usr/local/bin/"):
                self.assertIn(base, tools, path)
            elif path.startswith("/etc/systemd/system/"):
                self.assertIn(path[len("/etc/systemd/system/"):], u, path)
            else:
                self.assertIn(path, u, path)
        for svc in re.search(r"for u in ([a-z ]+); do restart_dropin", read(RESIL)).group(1).split():
            self.assertIn("%s.service.d/10-rdocker-restart.conf" % svc, u)
        for need in ("/etc/sudoers.d/rd-docker", "05-rdocker-hardening.conf", "/var/lib/rdocker-docker.img",
                     "/var/lib/rdocker-rr.xfs", "/var/lib/rdocker-rr.stage", "rd-rrfs.service", "/var/lib/docker.pre-rdocker",
                     "disable-linger", "userdel -r", "DOCKER-USER", "/etc/wsl.conf", "/etc/apt/keyrings/docker.asc"):
            self.assertIn(need, u)
        self.assertIn('IMG="${RD_RRFS_IMG:-/var/lib/rdocker-rr.xfs}"', read(RRFS))
        # every shared file provision backs up is one unprovision restores
        for f in re.search(r"for p in (/etc/docker/daemon.json[^;]+);", read(PROV)).group(1).replace("\\\n", " ").split():
            self.assertIn(f, u)

    def test_only_rd_rrfs_own_binds_under_rr_are_unmounted(self):
        """~/rr/log or ~/rr/spool is ours only when it is the bind from the keep dir; another mount there is
        the box's own and is never touched (and only one layer of ours comes off)."""
        u = read(UNPROV)
        fn = re.search(r"^keep_bound\(\) \{.*?^\}\n", u, re.M | re.S).group(0)
        tmp = tempfile.mkdtemp(prefix="rdk-unprov-", dir="/tmp")
        self.addCleanup(shutil.rmtree, tmp, True)
        keep, other = os.path.join(tmp, "keep", "log"), os.path.join(tmp, "other")
        os.makedirs(keep)
        os.makedirs(other)
        os.symlink(keep, os.path.join(tmp, "bound"))                   # what a bind shows: the same dir
        def bound(a, b):
            return subprocess.run(["/bin/bash", "-c", fn + 'keep_bound "$1" "$2"', "_", a, b]).returncode == 0
        self.assertTrue(bound(os.path.join(tmp, "bound"), keep))
        self.assertFalse(bound(other, keep))
        self.assertFalse(bound(os.path.join(tmp, "absent"), os.path.join(tmp, "absent")))
        step = u[u.index("# --- 4. ~/rr on its reflink XFS image"):u.index("# --- 5. unit files")]
        self.assertIn('keep_bound "$RR/$d" "$RR_KEEP/$d"', step)
        self.assertNotIn('unmount_all "$RR/log"', step)

    def test_only_ours_and_never_tailscale(self):
        u = read(UNPROV)
        self.assertIn('OUR_LABELS="rdocker.rrun rdocker.keep rdocker.ttl rdocker.placed"', u)
        self.assertNotRegex(u, r"docker (system|container|image|volume) prune")
        run_lines = [ln for ln in u.splitlines() if not ln.lstrip().startswith(("#", "echo "))]
        self.assertFalse([ln for ln in run_lines if re.search(r"\btailscale (logout|down|set)", ln)])  # printed, never run
        self.assertIn('echo "     sudo tailscale logout"', u)
        self.assertNotRegex(u, r"rm -rf /(\s|$)")
        self.assertIn("never purged", u)                                    # base tools stay
        self.assertIn('"0 600"', u)                                         # the record must be root-only to be sourced
        self.assertIn("export DOCKER_HOST=unix:///var/run/docker.sock", u)   # only the local daemon is ever asked
        self.assertNotIn("CreatedAt", u)                                    # ownership = labels, never timestamps
        self.assertNotRegex(u, r"\bact (env DEBIAN_FRONTEND=noninteractive )?apt-get purge")   # only via safe_purge
        self.assertNotRegex(u, r"iptables -F")                              # never a chain flush
        self.assertRegex(u, r"systemctl reload ssh")
        self.assertNotRegex(u, r"systemctl restart ssh")

    def test_provision_records_prior_state_once_before_any_change(self):
        s = read(PROV)
        i = s.index("record_prior_state; fi")
        self.assertLess(i, s.index("# 0. WSL isolation"))
        self.assertLess(i, s.index("# 1. packages"))
        self.assertIn('elif [ ! -f "$PRIOR" ]', s)                          # never rewritten by a re-run
        self.assertIn("/etc/rdocker/added-keys", s)


class VerifyLockdown(unittest.TestCase):
    """rd-verify's lock-down rows, fed fixtures through its test hooks."""

    GOOD_SSHD = ("passwordauthentication no\nkbdinteractiveauthentication no\npermitrootlogin no\n"
                 "authenticationmethods publickey\nmaxauthtries 3\nlogingracetime 20\nx11forwarding no\n"
                 "allowagentforwarding no\nallowusers rd omid\n")
    GOOD_UFW = ("Status: active\nDefault: deny (incoming), allow (outgoing), disabled (routed)\n\n"
                "To                         Action      From\n22/tcp on tailscale0         ALLOW IN    Anywhere\n"
                "41641/udp                  ALLOW IN    Anywhere\n")
    GOOD_SS = ("tcp LISTEN 0 128 127.0.0.1:22 0.0.0.0:* users:((\"sshd\",pid=1,fd=3))\n"
               "tcp LISTEN 0 128 100.64.1.2:2222 0.0.0.0:* users:((\"sshd\",pid=1,fd=4))\n"
               "udp UNCONN 0 0 0.0.0.0:41641 0.0.0.0:* users:((\"tailscaled\",pid=2,fd=9))\n"
               "tcp LISTEN 0 4096 [::1]:631 [::]:*\n")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rdk-vl-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def verify(self, **files):
        env = {}
        for name, text in files.items():
            p = os.path.join(self.tmp, name)
            with open(p, "w") as f:
                f.write(text)
            env[{"sshd": "RD_SSHD_T_FILE", "ufw": "RD_UFW_FILE", "ss": "RD_SS_FILE", "rs": "RD_REPORTER_FILE"}[name]] = p
        r = subprocess.run(["/bin/bash", VERIFY], capture_output=True, text=True, timeout=60,
                           env=rdmods.child_env(self.tmp, **env))
        return {ln.split()[1]: ln.split()[0] for ln in r.stdout.splitlines() if ln.strip()}

    def test_good_sshd_ufw_and_listeners_pass(self):
        out = self.verify(sshd=self.GOOD_SSHD, ufw=self.GOOD_UFW, ss=self.GOOD_SS)
        for k in ("ssh-key-only", "ssh-allowusers", "ufw-active", "ufw-default-deny", "ufw-tailscale-udp",
                  "ufw-only-tailscale", "no-exposed-listeners"):
            self.assertEqual(out[k], "PASS", k)

    def test_password_auth_possible_fails(self):
        out = self.verify(sshd=self.GOOD_SSHD.replace("passwordauthentication no", "passwordauthentication yes"))
        self.assertEqual(out["ssh-key-only"], "FAIL")
        self.assertEqual(self.verify(sshd=self.GOOD_SSHD.replace("rd omid", "omid"))["ssh-allowusers"], "FAIL")

    def test_ufw_inactive_or_open_rule_fails(self):
        self.assertEqual(self.verify(ufw="Status: inactive\n")["ufw-active"], "FAIL")
        lan = self.GOOD_UFW + "22/tcp                     ALLOW IN    192.168.1.0/24\n"
        self.assertEqual(self.verify(ufw=lan)["ufw-only-tailscale"], "FAIL")

    def test_exposed_listener_fails(self):
        out = self.verify(ss=self.GOOD_SS + "tcp LISTEN 0 128 0.0.0.0:631 0.0.0.0:* users:((\"cupsd\",pid=5,fd=6))\n")
        self.assertEqual(out["no-exposed-listeners"], "FAIL")
        out = self.verify(ss=self.GOOD_SS + "tcp LISTEN 0 128 *:5353 *:*\n")
        self.assertEqual(out["no-exposed-listeners"], "FAIL")

    def test_reporter_secret_perms_checked(self):
        self.assertEqual(self.verify(rs="x")["reporter-secret-0600"], "FAIL")    # missing owner/mode on this box

    def test_every_lockdown_piece_has_a_row(self):
        s = read(VERIFY)
        for name in ("ssh-key-only", "ssh-allowusers", "ufw-active", "ufw-default-deny", "ufw-only-tailscale",
                     "docker-user-chain", "docker-no-tcp", "docker-socket-660", "docker-group-only-rd", "services-off",
                     "no-exposed-listeners", "reporter-secret-0600", "unattended-timer"):
            self.assertIn(name, s)


class Netcheck(unittest.TestCase):
    """The `ip` stub is a tiny model of one host: a default route, per-device IPv4 addresses and admin state
    live in files under self.net, and `ip link set` really changes the admin state. /sys/class/net is faked
    under self.sys (a `device` entry marks a physical NIC, `carrier` its cable)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rdk-net-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bin = os.path.join(self.tmp, "bin")
        self.net = os.path.join(self.tmp, "net")
        self.sys = os.path.join(self.tmp, "sys")
        for d in (self.bin, self.net, self.sys):
            os.makedirs(d)
        self.state = os.path.join(self.tmp, "count")
        self.log = os.path.join(self.tmp, "calls")
        self.now = 100000
        self.stub("logger", "exit 0")
        self.stub("sleep", "exit 0")
        self.stub("timeout", 'shift; exec "$@"')
        self.stub("systemctl", 'echo "systemctl $*" >> "%s"' % self.log)
        self.stub("ip", r"""N=%s; L=%s
case "$*" in
  "-4 route show default") [ -e "$N/routefail" ] && exit 1; cat "$N/route" 2>/dev/null ;;
  "-4 -o addr show dev "*) [ -e "$N/addrfail" ] && exit 1; d=$6; cat "$N/addr.$d" 2>/dev/null ;;
  "-o link show dev "*) d=$5; if [ -e "$N/down.$d" ]; then echo "2: $d: <BROADCAST,MULTICAST>"; else echo "2: $d: <BROADCAST,MULTICAST,UP,LOWER_UP>"; fi ;;
  "link set dev "*" down") echo "ip $*" >> "$L"; : > "$N/down.$4" ;;
  "link set dev "*" up") echo "ip $*" >> "$L"; [ -e "$N/fail-up.$4" ] && exit 2; rm -f "$N/down.$4" ;;
esac
exit 0""" % (self.net, self.log))
        self.nic("enp0s31f6")
        self.healthy("enp0s31f6")

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/bash\n" + body + "\n")
        os.chmod(p, 0o755)

    def put(self, path, text):
        with open(path, "w") as f:
            f.write(text)

    def nic(self, dev, physical=True, carrier=True):
        d = os.path.join(self.sys, dev)
        os.makedirs(d, exist_ok=True)
        if physical:
            os.makedirs(os.path.join(d, "device"), exist_ok=True)
        self.put(os.path.join(d, "carrier"), "1\n" if carrier else "0\n")

    def healthy(self, dev):
        self.put(os.path.join(self.net, "route"), "default via 10.0.0.1 dev %s proto dhcp metric 100\n" % dev)
        self.put(os.path.join(self.net, "addr." + dev), "2: %s    inet 10.0.0.217/24 scope global\n" % dev)

    def lose_lease(self, dev):           # what dell1 did: address and routes vanish, cable stays in
        for f in ("route", "addr." + dev):
            p = os.path.join(self.net, f)
            if os.path.exists(p):
                os.remove(p)

    def run_check(self, ts_ok=True, wsl="0", minutes=2):
        self.now += minutes * 60
        self.stub("tailscale", "exit %d" % (0 if ts_ok else 1))
        return subprocess.run(["/bin/bash", NETCHECK], capture_output=True, text=True, timeout=30,
                              env=rdmods.child_env(self.tmp, self.bin, RD_NETCHECK_STATE=self.state,
                                                   RD_NETCHECK_LANDIR=self.tmp, RD_NETCHECK_SYS=self.sys,
                                                   RD_NETCHECK_WSL=wsl, RD_NETCHECK_NOW=str(self.now)))

    def calls(self):
        return read(self.log) if os.path.exists(self.log) else ""

    def bounces(self, dev="enp0s31f6"):
        return self.calls().count("ip link set dev %s down" % dev)

    def is_down(self, dev="enp0s31f6"):
        return os.path.exists(os.path.join(self.net, "down." + dev))

    def restarts(self):
        return self.calls().count("restart tailscaled")

    def test_restarts_only_after_three_failures_in_a_row(self):
        for _ in range(2):
            self.assertEqual(self.run_check(False).returncode, 0)
        self.assertEqual(self.restarts(), 0)
        self.run_check(False)
        self.assertEqual(self.restarts(), 1)
        self.assertEqual(read(self.state).strip(), "0")          # counter resets after the restart

    def test_a_success_resets_the_streak(self):
        for ok in (False, False, True, False, False):
            self.run_check(ok)
        self.assertEqual(self.restarts(), 0)

    def test_healthy_host_is_never_touched(self):
        for _ in range(10):
            r = self.run_check()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stderr, "")
        self.assertEqual(self.calls(), "")

    def test_lost_lease_with_cable_in_bounces_the_uplink_once_and_leaves_it_admin_up(self):
        self.run_check()                                         # healthy: records enp0s31f6
        self.lose_lease("enp0s31f6")
        self.run_check()
        self.assertEqual(self.bounces(), 0)                      # one bad check is not enough
        self.run_check()
        self.assertEqual(self.bounces(), 1)
        self.assertFalse(self.is_down())                         # the bounce ends with the link up
        self.assertNotIn("systemctl", self.calls())              # never a service restart

    def test_uplink_survives_a_reboot_via_landir(self):
        self.run_check()
        os.remove(self.state)                                    # /run is wiped by a reboot
        if os.path.exists(self.state + ".lan"):
            os.remove(self.state + ".lan")
        self.lose_lease("enp0s31f6")
        self.run_check(); self.run_check()
        self.assertEqual(self.bounces(), 1)

    def test_a_long_outage_bounces_at_most_once_per_10_minutes(self):
        self.run_check()
        self.lose_lease("enp0s31f6")
        for _ in range(15):                                      # 30 minutes still broken
            self.run_check()
        self.assertEqual(self.bounces(), 3)

    def test_unplugged_cable_is_left_alone(self):
        self.run_check()
        self.lose_lease("enp0s31f6")
        self.nic("enp0s31f6", carrier=False)
        for _ in range(5):
            self.run_check()
        self.assertEqual(self.bounces(), 0)

    def test_host_with_no_ipv4_default_ever_is_never_touched(self):
        self.lose_lease("enp0s31f6")                             # e.g. IPv6-only, or fresh boot without DHCP
        for _ in range(5):
            self.run_check()
        self.assertEqual(self.calls(), "")

    def test_virtual_default_route_device_is_never_recorded_or_bounced(self):
        self.nic("tailscale0", physical=False)
        self.healthy("tailscale0")
        self.lose_lease("tailscale0")
        self.put(os.path.join(self.net, "route"), "default dev tailscale0\n")
        for _ in range(5):
            self.run_check()
        self.assertEqual(self.calls(), "")

    def test_failed_link_up_is_retried_on_the_next_check(self):
        self.run_check()
        self.lose_lease("enp0s31f6")
        self.put(os.path.join(self.net, "fail-up.enp0s31f6"), "")
        self.run_check(); self.run_check()
        self.assertTrue(self.is_down())
        os.remove(os.path.join(self.net, "fail-up.enp0s31f6"))
        self.run_check()
        self.assertFalse(self.is_down())

    def test_device_taken_down_on_purpose_stays_down(self):
        self.run_check()
        self.put(os.path.join(self.net, "down.enp0s31f6"), "")   # admin downed it; we never bounced
        for _ in range(3):
            self.run_check()
        self.assertTrue(self.is_down())

    def test_host_moved_onto_a_bridge_is_never_touched(self):
        self.run_check()                                         # eth NIC recorded as the uplink
        self.nic("br0", physical=False)
        self.lose_lease("enp0s31f6")                             # the NIC is now a bridge port, no IPv4
        self.healthy("br0")                                      # the bridge carries address + default route
        for _ in range(5):
            self.run_check()
        self.assertEqual(self.calls(), "")

    def test_failed_address_query_is_not_a_lost_address(self):
        self.run_check()
        os.remove(os.path.join(self.net, "route"))
        self.put(os.path.join(self.net, "addrfail"), "")         # `ip addr` itself errors
        for _ in range(4):
            self.run_check()
        self.assertEqual(self.bounces(), 0)

    def test_failed_route_query_is_not_a_missing_route(self):
        self.run_check()
        self.lose_lease("enp0s31f6")
        self.put(os.path.join(self.net, "routefail"), "")
        for _ in range(4):
            self.run_check()
        self.assertEqual(self.bounces(), 0)

    def test_device_downed_on_purpose_right_after_a_good_bounce_stays_down(self):
        self.run_check()
        self.lose_lease("enp0s31f6")
        self.run_check(); self.run_check()
        self.assertEqual(self.bounces(), 1)
        self.healthy("enp0s31f6")
        self.put(os.path.join(self.net, "down.enp0s31f6"), "")
        self.run_check(minutes=1)
        self.assertTrue(self.is_down())

    def test_wsl_skips_the_lan_check(self):
        self.run_check(wsl="1")
        self.lose_lease("enp0s31f6")
        for _ in range(4):
            self.run_check(wsl="1")
        self.assertEqual(self.calls(), "")

    def test_units_run_every_2_min(self):
        t = read(os.path.join(SERVER, "rd-netcheck.timer"))
        self.assertIn("OnUnitActiveSec=2min", t)
        self.assertIn("ExecStart=/usr/local/bin/rd-netcheck", read(os.path.join(SERVER, "rd-netcheck.service")))


class Verify(unittest.TestCase):
    def test_every_resilience_piece_has_a_check(self):
        s = read(VERIFY)
        for name in ("mask-$t", "logind-ignore-lid-idle", "boot-$u", "restart-$u", "timer-$t", "watchdog",
                     "panic-sysctl", "ac-power", "unattended-upgrades", "tailscale-auto-update", "docker-live-restore",
                     "reporter-boot", "power-sampler", "archive-timer"):
            self.assertIn(name, s)

    def test_prints_only_status_lines_and_fails_loudly_without_systemd(self):
        r = subprocess.run(["/bin/bash", VERIFY], capture_output=True, text=True, timeout=60,
                           env=rdmods.child_env(rdmods.TEST_HOME))
        self.assertEqual(r.returncode, 1)                      # nothing is set up on this machine
        lines = [ln for ln in r.stdout.splitlines() if ln]
        self.assertTrue(lines and all(ln.split()[0] in ("PASS", "FAIL", "SKIP") for ln in lines), r.stdout)
        self.assertTrue(any(ln.startswith("FAIL mask-sleep") for ln in lines))


class Tune(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rdk-tune-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.rr = os.path.join(self.tmp, "rr")
        for d in ("w", "deps", "slots"):
            os.makedirs(os.path.join(self.rr, d))
        self.cap = os.path.join(self.rr, "slots.cap")
        self.bin = os.path.join(self.tmp, "bin")
        os.makedirs(self.bin)

    def meminfo(self, total_kb, avail_kb):
        p = os.path.join(self.tmp, "meminfo")
        with open(p, "w") as f:
            f.write("MemTotal:       %d kB\nMemAvailable:   %d kB\n" % (total_kb, avail_kb))
        return p

    def conf(self, **kv):
        p = os.path.join(self.tmp, "tune.conf")
        with open(p, "w") as f:
            f.write("".join("%s=%s\n" % kv_ for kv_ in sorted({"RD_USER": "nobody", "MAX_SLOTS": 4,
                                                                "IS_HOME": 0, **kv}.items())))
        return p

    def tune(self, *args, mem=(1000, 900), temp=None, conf=None, **extra):
        extra.setdefault("RD_OS", "Linux")   # the Linux defaults, also when the suite runs on a Mac
        extra.setdefault("RD_FINDMNT", "false")   # never the worker's own ~/rr mount
        files = []
        if temp is not None:
            t = os.path.join(self.tmp, "temp1_input")
            with open(t, "w") as f:
                f.write(str(temp * 1000))
            files = [t]
        env = rdmods.child_env(self.tmp, self.bin, RD_CONF=self.conf(**(conf or {})), RD_MEMINFO=self.meminfo(*mem),
                               RD_CAP_FILE=self.cap, RD_RR_ROOT=self.rr, RD_STATE_DIR=os.path.join(self.tmp, "st"),
                               RD_NO_SERVICES="1", RD_TEMP_FILES=" ".join(files) or "/nonexistent", **extra)
        return subprocess.run(["/bin/bash", TUNE] + list(args), capture_output=True, text=True, env=env, timeout=60)

    def test_cap_follows_memory_and_temperature(self):
        for mem, temp, want in (((1000, 900), 40, "4"), ((1000, 200), 40, "2"), ((1000, 100), 40, "1"),
                                ((1000, 900), 82, "2"), ((1000, 900), 95, "1"), ((0, 0), 40, "1")):
            r = self.tune(mem=mem, temp=temp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(read(self.cap).strip(), want, (mem, temp))
            self.assertIn("cap=" + want, r.stdout)

    # --- ~/rr prune. Mirrors are <slug>-<wt12>, store entries 32 hex chars (the runner's names).
    WT = ("a" * 12, "b" * 12, "c" * 12, "d" * 12, "e" * 12)

    def fake_df(self, base_gb, total_gb=100, mirror_gb=10, dep_gb=5):
        """RD_DF_CMD: free space follows what is left in w/ and deps/, so eviction moves it."""
        p = os.path.join(self.bin, "fake-df")
        with open(p, "w") as f:
            f.write("#!/bin/sh\nn=$(/bin/ls \"$1/w\" | /usr/bin/wc -l); d=$(/bin/ls \"$1/deps\" | /usr/bin/wc -l)\n"
                    "t=$(( %d * 1048576 )); u=$(( (%d + n * %d + d * %d) * 1048576 ))\n"
                    "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                    "echo \"fake $t $u $(( t - u )) 0%% /\"\n" % (total_gb, base_gb, mirror_gb, dep_gb))
        os.chmod(p, 0o755)
        return p

    def entry(self, kind, name, age_s):
        p = os.path.join(self.rr, kind, name)
        os.makedirs(os.path.join(p, "node_modules"))
        t = time.time() - age_s
        os.utime(p, (t, t))
        return p

    def mirror(self, i, age_s, slug="repo"):
        return self.entry("w", "%s-%s" % (slug, self.WT[i]), age_s)

    def dep(self, i, age_s):
        return self.entry("deps", ("%x" % i) * 32, age_s)

    def who(self, slot, pid, wt="", slug="repo"):
        lock = os.path.join(self.rr, "slots", str(slot))
        open(lock, "a").close()
        with open(lock + ".who", "w") as f:
            f.write("%s %d %d%s\n" % (slug, time.time(), pid, (" " + wt) if wt else ""))
        return lock

    def sleeper(self):
        p = subprocess.Popen(["/bin/sleep", "30"])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        return p.pid

    def hold(self, lock):
        """Hold the slot flock like the runner (perl flock(2): no util-linux flock on macOS) -> pid."""
        ready = lock + ".ready"
        p = subprocess.Popen(["/usr/bin/perl", "-e", 'use Fcntl ":flock"; open(my $f, "+<", $ARGV[0]) or die;'
                              ' flock($f, LOCK_EX) or die; open(my $r, ">", $ARGV[1]); close $r; sleep 30',
                              lock, ready])
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        for _ in range(100):
            if os.path.exists(ready):
                break
            time.sleep(0.05)
        os.utime(lock)   # the runner bumps the lock, then writes .who (not older than the lock)
        return p.pid

    def prune(self, base_gb=0, conf=None, **extra):
        r = self.tune(RD_DF_CMD=self.fake_df(base_gb), conf=conf, **extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r

    def exists(self, *paths):
        return tuple(os.path.exists(p) for p in paths)

    def spare(self, kind, i, age_s):
        return self.entry("deps", ".%s-%s" % (kind, ("%x" % i) * 32), age_s)

    def test_prune_removes_idle_ready_copies_and_junk_every_time(self):
        idle, fresh = self.spare("ready", 1, 7200), self.spare("ready", 2, 60)
        junk, making, entry = self.spare("junk", 3, 7200), self.spare("junk", 4, 60), self.dep(5, 7200)
        os.makedirs(os.path.join(junk, "node_modules", "ro", "sub"))
        shared = os.path.join(self.tmp, "shared")                       # a file in it that is used elsewhere too
        open(shared, "w").close()
        os.chmod(shared, 0o444)
        os.link(shared, os.path.join(junk, "node_modules", "ro", "f"))
        os.chmod(os.path.join(junk, "node_modules", "ro"), 0o555)
        os.utime(junk, (time.time() - 7200,) * 2)
        self.prune()
        self.assertEqual(os.stat(shared).st_mode & 0o777, 0o444)
        self.assertEqual(os.listdir(os.path.join(self.rr, ".trash")), [])
        self.assertEqual(self.exists(idle, fresh, junk, making, entry), (False, True, False, True, True))
        os.utime(fresh, (time.time() - 7200,) * 2)
        self.prune()                                                   # inside the 30 min of the age rules
        self.assertEqual(self.exists(fresh, making, entry), (False, True, True))

    def test_low_disk_takes_every_ready_copy_before_a_mirror_or_an_entry(self):
        ready, making = self.spare("ready", 1, 0), self.spare("junk", 2, 0)
        mirror, entry = self.mirror(0, 7200), self.dep(3, 7200)
        df = os.path.join(self.bin, "spare-df")                        # low until both copies are gone
        with open(df, "w") as f:
            f.write("#!/bin/sh\necho head\nn=$(/bin/ls -A \"$1/deps\" | /usr/bin/grep -c '^[.]')\n"
                    "[ $n = 0 ] && free=50 || free=10\necho \"fs 104857600 0 $((free * 1048576)) 0% /\"\n")
        os.chmod(df, 0o755)
        r = self.tune(RD_DF_CMD=df)
        self.assertEqual(self.exists(ready, making, mirror, entry), (False, False, True, True), r.stdout)

    def test_prune_removes_only_old_mirrors_and_deps(self):
        old, new = self.mirror(0, 4 * 86400), self.mirror(1, 0)
        dold, dnew = self.dep(1, 4 * 86400), self.dep(2, 0)
        r = self.prune()
        self.assertEqual(self.exists(old, new, dold, dnew), (False, True, False, True))
        self.assertIn("rd-tune: prune rm mirror repo-%s (unused 2d" % self.WT[0], r.stdout)
        self.assertIn("rd-tune: prune rm store entry %s (unused 2d" % ("1" * 32), r.stdout)
        self.assertEqual(os.listdir(os.path.join(self.rr, ".trash")), [])

    def test_age_rule_runs_every_30_min_only(self):
        self.prune()
        old = self.mirror(0, 4 * 86400)
        self.prune()                       # cooldown: not again within 30 min, and the disk is fine
        self.assertTrue(os.path.exists(old))

    def test_busy_slot_no_longer_blocks_age_pruning_but_its_mirror_is_kept(self):
        used, idle = self.mirror(0, 4 * 86400), self.mirror(1, 4 * 86400)
        dold = self.dep(1, 4 * 86400)
        lock = os.path.join(self.rr, "slots", "0")
        open(lock, "a").close()
        pid = self.hold(lock)
        self.who(0, pid, self.WT[0])
        self.prune()
        self.assertEqual(self.exists(used, idle, dold), (True, False, False))

    def test_live_pid_protects_its_mirror_even_on_a_free_slot(self):
        used, idle = self.mirror(0, 4 * 86400), self.mirror(1, 4 * 86400)
        self.who(3, self.sleeper(), self.WT[0])
        self.prune(base_gb=75)             # disk pressure too: still never the used one
        self.assertEqual(self.exists(used, idle), (True, False))

    def test_old_format_who_protects_the_whole_repo(self):
        a, b, other = self.mirror(0, 4 * 86400), self.mirror(1, 4 * 86400), self.mirror(2, 4 * 86400, slug="x")
        self.who(0, self.sleeper())
        self.prune()
        self.assertEqual(self.exists(a, b, other), (True, True, False))

    def test_held_slot_with_garbled_who_protects_every_mirror(self):
        a = self.mirror(0, 4 * 86400)
        lock = os.path.join(self.rr, "slots", "0")
        open(lock, "a").close()
        self.hold(lock)
        with open(lock + ".who", "w") as f:
            f.write("garbage\n")
        self.prune(base_gb=85)
        self.assertTrue(os.path.exists(a))

    def test_stale_who_with_dead_pid_does_not_protect(self):
        dead = subprocess.Popen(["/usr/bin/true"])
        dead.wait()
        m = self.mirror(0, 4 * 86400)
        self.who(0, dead.pid, self.WT[0])
        self.prune()
        self.assertFalse(os.path.exists(m))

    def test_recent_guard_keeps_entries_used_in_the_last_30_min(self):
        recent, d_recent = self.mirror(0, 10 * 60), self.dep(1, 10 * 60)
        saving = self.entry("deps", ".tmp-%s.123" % ("2" * 32), 40 * 60)        # a store save: 1 h
        stale_save = self.entry("deps", ".tmp-%s.124" % ("3" * 32), 2 * 3600)
        r = self.prune(base_gb=70)        # 5 GB free: everything eligible would go
        self.assertEqual(self.exists(recent, d_recent, saving, stale_save), (True, True, True, False), r.stdout)

    def test_disk_pressure_removes_lru_mirrors_until_target(self):
        # 100 GB disk, 30 base + 5 mirrors x 10 + 2 deps x 5 = 90 used: 10% free. The target (25% and
        # 30 GB) is reached after the two least recently used mirrors; the rest and the store stay.
        ms = [self.mirror(i, (i + 1) * 3600) for i in range(5)]      # ms[4] = least recently used
        ds = [self.dep(i + 1, 10 * 3600) for i in range(2)]
        r = self.prune(base_gb=30)
        self.assertEqual(self.exists(*ms), (True, True, True, False, False), r.stdout)
        self.assertEqual(self.exists(*ds), (True, True))
        self.assertIn("rd-tune: prune rm mirror repo-%s (disk low: 10%% / 10 GB free" % self.WT[4], r.stdout)

    def test_disk_pressure_also_when_only_gb_is_low(self):
        # 80 GB (80%) free: low only by the GB rule here; one mirror (the older) brings it to 90 GB
        ms = [self.mirror(i, (i + 1) * 3600) for i in range(2)]
        r = self.prune(base_gb=0, PRUNE_MIN_FREE_PCT="1", PRUNE_TARGET_FREE_PCT="1",
                       PRUNE_MIN_FREE_GB="81", PRUNE_TARGET_FREE_GB="85")   # 80 GB free < 81 GB
        self.assertEqual(self.exists(*ms), (True, False), r.stdout)

    def test_disk_pressure_prunes_deps_after_mirrors(self):
        # 45 base + 3 mirrors + 4 deps = 95 used. The active and the recent mirror stay; the old one
        # goes first, then store entries LRU until 30 GB / 30% are free (the newest entry survives).
        active, recent, old = self.mirror(0, 9 * 3600), self.mirror(1, 60), self.mirror(2, 5 * 3600)
        self.who(0, self.sleeper(), self.WT[0])
        ds = [self.dep(i + 1, (i + 1) * 3600) for i in range(4)]
        r = self.prune(base_gb=45)
        self.assertEqual(self.exists(active, recent, old), (True, True, False), r.stdout)
        self.assertEqual(self.exists(*ds), (True, False, False, False), r.stdout)
        lines = [ln for ln in r.stdout.splitlines() if ln.startswith("rd-tune: prune rm")]
        self.assertEqual([ln.split()[3] for ln in lines], ["mirror", "store", "store", "store"])
        self.assertEqual(lines[1].split()[5], "4" * 32)

    def test_a_disk_below_half_its_minimum_gives_up_young_finished_mirrors_never_one_in_use(self):
        # Every mirror is younger than the recent guard; only the finished ones older than a minute may go.
        active, finished, just_used = self.mirror(0, 300), self.mirror(1, 300), self.mirror(2, 5)
        self.who(0, self.sleeper(), self.WT[0])
        store = self.dep(1, 300)
        r = self.prune(base_gb=57)
        self.assertEqual(self.exists(active, finished, just_used, store), (True, False, True, True), r.stdout)

    def test_disk_fine_leaves_young_entries_alone(self):
        ms = [self.mirror(i, 3600) for i in range(2)]
        self.prune(base_gb=0)
        self.assertEqual(self.exists(*ms), (True, True))

    def test_real_worktree_mirror_last_use_and_git_cleanup(self):
        """A real mirror: last use includes its worktree index (the runner's checkout rewrites it), and
        an evicted one leaves no worktree record and no refs/rrun/<wt12> behind."""
        git = ["/usr/bin/git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "init.defaultBranch=main"]
        src, bare = os.path.join(self.tmp, "src"), os.path.join(self.rr, "git", "repo.git")
        subprocess.run(git + ["init", "-q", src], check=True)
        subprocess.run(git + ["-C", src, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(git + ["clone", "-q", "--bare", src, bare], check=True)
        names = ["repo-" + self.WT[i] for i in (0, 1)]
        for i, n in enumerate(names):
            subprocess.run(git + ["-C", bare, "update-ref", "refs/rrun/" + self.WT[i], "HEAD"], check=True)
            subprocess.run(git + ["-C", bare, "worktree", "add", "-q", "--detach", os.path.join(self.rr, "w", n)],
                           check=True)
        past = time.time() - 4 * 86400
        for n in names:
            os.utime(os.path.join(self.rr, "w", n), (past, past))
        for root, dirs, files in os.walk(os.path.join(bare, "worktrees", names[0])):
            for f in files:                      # mirror 0: dir and worktree files all old = unused
                os.utime(os.path.join(root, f), (past, past))
        self.prune()
        self.assertEqual(self.exists(*[os.path.join(self.rr, "w", n) for n in names]), (False, True))
        wl = subprocess.run(git + ["-C", bare, "worktree", "list"], capture_output=True, text=True).stdout
        refs = subprocess.run(git + ["-C", bare, "for-each-ref", "refs/rrun"], capture_output=True, text=True).stdout
        self.assertNotIn(names[0], wl)
        self.assertIn(names[1], wl)
        self.assertEqual((self.WT[0] in refs, self.WT[1] in refs), (False, True))

    def test_tune_conf_sets_the_thresholds(self):
        m = self.mirror(0, 3600)
        r = self.prune(base_gb=0, conf={"PRUNE_MIN_FREE_GB": 95, "PRUNE_TARGET_FREE_GB": 95})   # 90 GB free = low
        self.assertFalse(os.path.exists(m), r.stdout)

    # --- ~/rr loop-mounted from an rd-rrfs disk image: root fstrims it while the disk holding the image is low.
    # The fake df: ~/rr roomy; the image file's disk 5 % free; anything else roomy.
    def image_disk(self, mounted=True, fstype="ext4", link=False):
        under = os.path.realpath(os.path.join(self.tmp, "varlib"))   # what rd-tune resolves (macOS: /private/tmp)
        os.makedirs(under, exist_ok=True)
        img = named = os.path.join(under, "rr.xfs")
        open(img, "a").close()
        if link:                                  # the loop device was given a symlink in another dir
            named = os.path.join(self.tmp, "elsewhere", "rr.xfs")
            os.makedirs(os.path.dirname(named), exist_ok=True)
            os.symlink(img, named)
        sysb = os.path.join(self.tmp, "sys", "loop7", "loop")
        os.makedirs(sysb, exist_ok=True)
        with open(os.path.join(sysb, "backing_file"), "w") as f:
            f.write(named + "\n")
        self.trim_log = os.path.join(self.tmp, "fstrim.log")
        stubs = {
            "fake-df": "#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                       'if [ "$1" = "%s" ]; then echo "fake 209715200 199229440 10485760 95%% /"\n'
                       'else echo "fake 209715200 0 209715200 0%% /x"; fi\n' % img,
            # `findmnt -n -o SOURCE --mountpoint <dir>` / `findmnt -n -o FSTYPE --target <path>`
            # FAKE_MNT_ONCE=<file>: the loop mount is there for the first SOURCE query only (a cutover unmounts it)
            "fake-findmnt": '#!/bin/sh\ncase "$3" in\n  SOURCE) [ "$5" = "%s" ] && %s || exit 0\n'
                            '    if [ -n "$FAKE_MNT_ONCE" ]; then [ -e "$FAKE_MNT_ONCE" ] && exit 0; : > "$FAKE_MNT_ONCE"; fi\n'
                            '    echo /dev/loop7 ;;\n  FSTYPE) echo %s ;;\nesac\nexit 0\n'
                            % (self.rr, "true" if mounted else "false", fstype),
            "fake-fstrim": '#!/bin/sh\necho "$*" >> "%s"\nexit ${FAKE_TRIM_RC:-0}\n' % self.trim_log,
        }
        for name, body in stubs.items():
            with open(os.path.join(self.bin, name), "w") as f:
                f.write(body)
            os.chmod(os.path.join(self.bin, name), 0o755)
        return dict(RD_DF_CMD=os.path.join(self.bin, "fake-df"), RD_FINDMNT=os.path.join(self.bin, "fake-findmnt"),
                    RD_SYS_BLOCK=os.path.join(self.tmp, "sys"), RD_FSTRIM=os.path.join(self.bin, "fake-fstrim"),
                    RD_UID="0")

    def trims(self):
        return read(self.trim_log).splitlines() if os.path.exists(self.trim_log) else []

    def test_image_disk_low_trims_rr_at_most_every_10_min_and_evicts_nothing(self):
        m = self.mirror(0, 3600)
        env = self.image_disk()
        r = self.tune(**env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.trims(), [self.rr])
        self.tune(**env)                                          # within 10 min: not again
        self.assertEqual(self.trims(), [self.rr])
        self.assertTrue(os.path.exists(m), r.stdout)              # ~/rr is roomy: its own rule never fires

    def test_unmounted_before_the_trim_neither_trims_nor_uses_up_the_cooldown(self):
        env = self.image_disk()
        self.tune(FAKE_MNT_ONCE=os.path.join(self.tmp, "mnt-once"), **env)
        self.assertEqual(self.trims(), [])
        self.tune(**env)                                          # mounted again: trimmed at once
        self.assertEqual(self.trims(), [self.rr])

    def test_failed_trim_logs_one_line(self):
        env = self.image_disk()
        r = self.tune(FAKE_TRIM_RC="1", **env)
        self.assertEqual([ln for ln in r.stdout.splitlines() if "fstrim" in ln], ["rd-tune: fstrim %s failed (rc 1)" % self.rr])

    def test_symlinked_image_is_measured_where_its_file_is(self):
        self.tune(**self.image_disk(link=True))
        self.assertEqual(self.trims(), [self.rr])

    def test_ram_volume_on_tmpfs_is_never_trimmed(self):
        self.tune(**self.image_disk(fstype="tmpfs"))
        self.assertEqual(self.trims(), [])

    def test_unwritable_cooldown_means_no_trim(self):
        env = self.image_disk()
        with open(os.path.join(self.tmp, "st"), "w"):   # the state dir path is a file: no cooldown can be recorded
            pass
        self.tune(**env)
        self.tune(**env)
        self.assertEqual(self.trims(), [])

    def test_no_loop_mount_at_rr_is_never_trimmed(self):
        # a rolled-back / staged image, or a plain ~/rr: the image file's disk is not ~/rr's business
        self.tune(**self.image_disk(mounted=False))
        self.assertEqual(self.trims(), [])

    def test_not_root_and_mac_never_trim(self):
        env = self.image_disk()
        self.tune(**{**env, "RD_UID": "1000"})
        r = self.mac_prune(0, **{**env, "RD_UID": "0"})   # root on a Mac: only the Darwin check stops it
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.trims(), [])

    # --- a Mac worker: `rd-tune prune` as rd (rd-worker-mac every 10 min, or rd's own prune-loop)
    def mac_prune(self, base_gb, *args, **extra):
        extra.setdefault("RD_DF_CMD", self.fake_df(base_gb))
        env = rdmods.child_env(self.tmp, self.bin, RD_CONF=self.conf(), RD_RR_ROOT=self.rr, RD_OS="Darwin", **extra)
        return subprocess.run(["/bin/bash", TUNE] + (list(args) or ["prune"]), capture_output=True, text=True,
                              env=env, timeout=60)

    def fake_docker(self):
        """A fake docker CLI (logs "$DOCKER_HOST $*") and a real unix socket standing in for Colima's."""
        import socket
        log = os.path.join(self.tmp, "docker.log")
        p = os.path.join(self.bin, "docker")
        with open(p, "w") as f:
            f.write('#!/bin/sh\necho "$DOCKER_HOST $*" >> "%s"\n'
                    '[ "$1" = version ] && echo "${FAKE_API:-1.47 1.47}"\nexit 0\n' % log)
        os.chmod(p, 0o755)
        sock = os.path.join(self.tmp, "docker.sock")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(sock)
        self.addCleanup(srv.close)
        return sock, log

    def docker_calls(self, log):
        return read(log).splitlines() if os.path.exists(log) else []

    def test_mac_pressure_starts_below_25_pct_free_with_a_10_min_guard(self):
        # 100 GB, 60 base + 2 mirrors x 10 = 80 used: 20 % free (not low on Linux). The 15-min-old mirror
        # goes (Linux keeps 30 min), which reaches the 30 % target; the 5-min-old one stays.
        old, new = self.mirror(0, 15 * 60), self.mirror(1, 5 * 60)
        r = self.mac_prune(60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.exists(old, new), (False, True), r.stdout)
        self.assertIn("rd-tune: prune rm mirror repo-%s (disk low: 20%% / 20 GB free" % self.WT[0], r.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.rr, "state", "tune", "prune")))   # its cooldowns: ~/rr/state
        r = self.tune(RD_DF_CMD=self.fake_df(60))                         # the same disk on Linux: not low
        self.assertTrue(os.path.exists(new))

    def test_mac_pressure_never_takes_a_mirror_a_run_uses(self):
        used, idle = self.mirror(0, 3 * 3600), self.mirror(1, 3 * 3600)
        lock = os.path.join(self.rr, "slots", "0")
        open(lock, "a").close()
        self.who(0, self.hold(lock), self.WT[0])
        r = self.mac_prune(80)                                            # 0 % free after both: still kept
        self.assertEqual(self.exists(used, idle), (True, False), r.stdout)

    def test_mac_prune_is_throttled_only_while_there_is_space(self):
        log = os.path.join(self.tmp, "taskpolicy.log")
        fake = os.path.join(self.bin, "taskpolicy")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "$1" >> "%s"\nshift\nexec "$@"\n' % log)
        os.chmod(fake, 0o755)
        self.assertEqual(self.mac_prune(80).returncode, 0)                # 20 % free: low
        self.assertFalse(os.path.exists(log))
        self.assertEqual(self.mac_prune(10).returncode, 0)                # 90 % free
        self.assertEqual(read(log), "-b\n")

    def test_linux_deletes_are_throttled_only_while_there_is_space(self):
        log = os.path.join(self.tmp, "ionice.log")
        fake = os.path.join(self.bin, "ionice")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "$1" >> "%s"\nshift\nexec "$@"\n' % log)
        os.chmod(fake, 0o755)
        gone = self.mirror(0, 3 * 3600)
        self.tune(RD_DF_CMD=self.fake_df(85))                             # low
        self.assertFalse(os.path.exists(gone))
        self.assertFalse(os.path.exists(log))
        gone = self.mirror(1, 3 * 86400)                                  # room: only the 2-day rule takes it
        r = subprocess.run(["/bin/bash", TUNE, "prune"], capture_output=True, text=True, timeout=60,
                           env=rdmods.child_env(self.tmp, self.bin, RD_CONF=self.conf(), RD_RR_ROOT=self.rr, RD_OS="Linux",
                                                RD_NO_SERVICES="1", RD_DF_CMD=self.fake_df(10)))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(gone))
        self.assertIn("-c3", read(log))

    def test_a_low_disk_is_emptied_by_several_deletes_at_once_at_normal_priority(self):
        log, seen = os.path.join(self.tmp, "rm.log"), os.path.join(self.tmp, "rm.seen")
        os.makedirs(seen)
        fake = os.path.join(self.bin, "rm")                               # waits up to 3 s for a second one
        with open(fake, "w") as f:
            f.write('#!/bin/bash\n[[ "$*" == *.trash/* ]] || exec /bin/rm "$@"\n'
                    ': > "%s/$$"; n=1\n'
                    'for i in 1 2 3 4 5 6; do n=$(ls "%s" | wc -l); [ $n -gt 1 ] && break; sleep 0.5; done\n'
                    'echo $n $(ps -o ni= -p $$) >> "%s"\n/bin/rm "$@"\n' % (seen, seen, log))
        os.chmod(fake, 0o755)

        def deletes(base_gb, age_s):
            gone = self.mirror(0, age_s)
            for i in range(100):
                os.makedirs(os.path.join(gone, "client", "node_modules", "p%d" % i))
            os.utime(gone, (time.time() - age_s,) * 2)
            r = self.mac_prune(base_gb)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(os.path.exists(gone))
            self.assertEqual(os.listdir(os.path.join(self.rr, ".trash")), [])
            rows = [tuple(map(int, ln.split())) for ln in read(log).splitlines()]
            shutil.rmtree(seen)
            os.makedirs(seen)
            os.unlink(log)
            return max(n for n, _ in rows), {ni for _, ni in rows}

        at_once, nice = deletes(10, 3 * 86400)                            # room: one, out of the jobs' way
        self.assertEqual(at_once, 1)
        self.assertGreater(min(nice), os.nice(0))
        at_once, nice = deletes(80, 3 * 3600)                             # low
        self.assertGreater(at_once, 1)
        self.assertEqual(nice, {os.nice(0)})

    def test_a_quiet_prune_gives_way_to_a_normal_one_once_the_disk_runs_low(self):
        """12-29: one that began with room kept nice 19 for 75 min while the jobs filled Ethan's Air."""
        log, low = os.path.join(self.tmp, "rm.log"), os.path.join(self.tmp, "low")
        fake = os.path.join(self.bin, "rm")                               # quiet: the disk fills while it deletes
        with open(fake, "w") as f:
            f.write('#!/bin/bash\n[[ "$*" == *.trash/* ]] || exec /bin/rm "$@"\nni=$(ps -o ni= -p $$)\n'
                    'echo $ni >> "%s"\n[ $ni -le %d ] || { : > "%s"; exec sleep 40; }\nexec /bin/rm "$@"\n'
                    % (log, os.nice(0), low))
        os.chmod(fake, 0o755)
        roomy, full, df = (os.path.join(self.tmp, "df-" + n) for n in ("roomy", "full", "filling"))
        os.rename(self.fake_df(10), roomy)
        os.rename(self.fake_df(80), full)
        with open(df, "w") as f:
            f.write('#!/bin/bash\n[ -e "%s" ] && exec "%s" "$@"\nexec "%s" "$@"\n' % (low, full, roomy))
        os.chmod(df, 0o755)
        gone, t0 = self.mirror(0, 3 * 86400), time.time()
        r = self.mac_prune(10, RD_DF_CMD=df, RD_PRUNE_WATCH_S="0.2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(time.time() - t0, 30)
        self.assertFalse(os.path.exists(gone))
        self.assertEqual(os.listdir(os.path.join(self.rr, ".trash")), [])
        nice = [int(ln) for ln in read(log).split()]
        self.assertGreater(nice[0], os.nice(0))
        self.assertEqual(nice[-1], os.nice(0))

    def test_prune_is_single_instance(self):
        m = self.mirror(0, 3 * 3600)
        lock = os.path.join(self.rr, "state", "prune.lock")
        os.makedirs(os.path.dirname(lock))
        open(lock, "a").close()
        self.hold(lock)
        r = self.mac_prune(80)
        self.assertEqual(r.returncode, 75, r.stderr)                      # another prune holds it: nothing done
        self.assertTrue(os.path.exists(m))

    def test_prune_loop_is_single_instance_and_logs(self):
        self.mirror(0, 3 * 3600)
        env = rdmods.child_env(self.tmp, self.bin, RD_CONF=self.conf(), RD_RR_ROOT=self.rr, RD_OS="Darwin",
                               RD_DF_CMD=self.fake_df(80))
        r = subprocess.run(["/bin/bash", TUNE, "prune-loop", "1"], env=env, capture_output=True, text=True,
                           timeout=30)                                    # returns at once: it detaches
        self.assertEqual(r.returncode, 0, r.stderr)
        pid = int(r.stdout.split("pid ")[1].rstrip(")\n"))
        self.addCleanup(lambda: subprocess.run(["/bin/kill", "-9", "--", "-%d" % pid], capture_output=True))
        self.assertEqual(os.getpgid(pid), pid)                            # its own session
        log = os.path.join(self.rr, "log", "prune.log")
        for _ in range(100):
            if os.path.exists(log) and "prune rm mirror" in read(log):
                break
            time.sleep(0.1)
        self.assertRegex(read(log), r"prune-loop start \(pid \d+, every 1s\)")
        self.assertRegex(read(log), r"\d{4}-\d\d-\d\dT\S+ rd-tune: prune rm mirror repo-")
        r = subprocess.run(["/bin/bash", TUNE, "prune-loop", "1"], env=env, capture_output=True, timeout=30)
        self.assertEqual(r.returncode, 75)

    def test_mac_prune_uses_the_accounts_own_docker_when_there_is_no_other(self):
        self.mirror(0, 60)                                                # 15 % free, nothing evictable
        sock, log = self.fake_docker()
        own = os.path.join(self.rr, "tools-docker", "bin")
        os.makedirs(own)
        os.rename(os.path.join(self.bin, "docker"), os.path.join(own, "docker"))
        r = self.mac_prune(75, RD_DOCKER_SOCK=sock)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("unix://%s info" % sock, self.docker_calls(log))

    def test_mac_pressure_prunes_colima_only_while_it_runs_and_no_slot_is_held(self):
        self.mirror(0, 60)                                                # 15 % free, nothing evictable
        sock, log = self.fake_docker()
        r = self.mac_prune(75, RD_DOCKER_SOCK=sock)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.docker_calls(log)
        host = "unix://" + sock
        self.assertIn(host + " info", calls)
        for want in ("container prune -f --filter until=24h --filter label!=rdocker.keep",
                     "image prune -a -f --filter until=10m --filter label!=rdocker.keep",
                     "volume prune -f --filter label!=rdocker.keep"):
            self.assertIn("%s %s" % (host, want), calls)
        self.assertIn("rd-tune: prune docker (disk low", r.stdout)
        # again within 10 min: not again (the normal 30-min docker pass already ran too)
        os.unlink(log)
        self.mac_prune(75, RD_DOCKER_SOCK=sock)
        self.assertEqual(self.docker_calls(log), [])

    def test_a_low_mac_gives_back_its_docker_disks_empty_space_while_runs_hold_slots(self):
        """12-29: minim4 was never idle, so 5 GB its databases no longer used stayed taken on the full volume."""
        self.mirror(0, 60)
        sock, _ = self.fake_docker()
        log, colima = os.path.join(self.tmp, "colima.log"), os.path.join(self.bin, "colima")
        with open(colima, "w") as f:
            f.write('#!/bin/sh\necho "$*" >> "%s"\n' % log)
        os.chmod(colima, 0o755)
        self.hold(self.who(0, os.getpid()))
        self.mac_prune(10, RD_DOCKER_SOCK=sock, RR_COLIMA=colima)
        self.assertNotIn("fstrim", read(log))                             # room: nothing
        self.mac_prune(75, RD_DOCKER_SOCK=sock, RR_COLIMA=colima)
        self.mac_prune(75, RD_DOCKER_SOCK=sock, RR_COLIMA=colima)         # not every minute
        self.assertEqual([c for c in read(log).splitlines() if "fstrim" in c], ["ssh -- sudo fstrim -a"])

    def vm_disk(self, name, used_pct):
        """A fake colima whose `ssh -- df` reports the VM's Docker disk as that full."""
        colima = os.path.join(self.bin, name)
        with open(colima, "w") as f:
            f.write('#!/bin/sh\ncase "$*" in *"df -Pk /var/lib/docker"*) echo Filesystem; '
                    'echo "/dev/vdb1 1000 %d %d x /var/lib/docker" ;; esac\n' % (used_pct * 10, 1000 - used_pct * 10))
        os.chmod(colima, 0o755)
        return colima

    def test_a_full_docker_disk_loses_old_leftovers_while_runs_hold_slots(self):
        """Three stopped build containers held 6 GB of a 10 GB Docker disk on a busy Mac with room of its own:
        jobs there met Postgres 53100 (disk full)."""
        sock, log = self.fake_docker()
        self.hold(self.who(0, os.getpid()))
        r = self.mac_prune(10, RD_DOCKER_SOCK=sock, RR_COLIMA=self.vm_disk("full", 95))
        prunes = [c.split(" ", 1)[1] for c in self.docker_calls(log) if " prune " in c]
        self.assertEqual(prunes, ["container prune -f --filter until=6h --filter label!=rdocker.keep",
                                  "image prune -f --filter until=6h --filter label!=rdocker.keep"], r.stderr)
        self.assertIn("rd-tune: prune docker (its own disk low: 5% free", r.stdout)

    def test_a_docker_disk_with_room_or_unknown_is_left_alone_while_runs_hold_slots(self):
        sock, log = self.fake_docker()
        self.hold(self.who(0, os.getpid()))
        for colima in (self.vm_disk("roomy", 60), "/usr/bin/false"):
            shutil.rmtree(os.path.join(self.rr, "state", "tune"), True)
            self.mac_prune(10, RD_DOCKER_SOCK=sock, RR_COLIMA=colima)
            self.assertEqual([c for c in self.docker_calls(log) if " prune " in c], [], colima)

    def test_mac_volume_prune_needs_api_1_42_on_both_ends(self):
        self.mirror(0, 60)
        sock, log = self.fake_docker()
        for api in ("1.41 1.47", "1.47 1.41", "unknown"):
            shutil.rmtree(os.path.join(self.rr, "state"), True)
            os.path.exists(log) and os.unlink(log)
            self.mac_prune(75, RD_DOCKER_SOCK=sock, FAKE_API=api)
            calls = " | ".join(self.docker_calls(log))
            self.assertIn("image prune -a -f --filter until=10m", calls)
            self.assertNotIn("volume prune", calls, api)

    def test_a_hung_docker_is_killed_not_waited_for(self):
        self.mirror(0, 60)
        sock, log = self.fake_docker()
        hang = os.path.join(self.bin, "docker")
        with open(hang, "w") as f:   # `info` answers; everything else hangs (and ignores ALRM like Go)
            f.write('#!/usr/bin/perl\n$SIG{ALRM} = "IGNORE"; exit 0 if $ARGV[0] eq "info"; sleep 300\n')
        os.chmod(hang, 0o755)
        env = rdmods.child_env(self.tmp, self.bin, RD_CONF=self.conf(), RD_RR_ROOT=self.rr, RD_OS="Darwin",
                               RD_DF_CMD=self.fake_df(75), RD_DOCKER_SOCK=sock)
        t0 = time.time()
        r = subprocess.run(["/bin/bash", "-c", '. "$0" --source; tmo 1 docker image ls; echo "rc=$?"', TUNE],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertLess(time.time() - t0, 10)
        self.assertIn("rc=124", r.stdout, r.stderr)

    def test_mac_docker_is_left_alone_when_colima_is_down_or_a_run_holds_a_slot(self):
        self.mirror(0, 60)
        sock, log = self.fake_docker()
        self.mac_prune(75, RD_DOCKER_SOCK=os.path.join(self.tmp, "no.sock"))   # Colima not running
        self.assertEqual(self.docker_calls(log), [])
        shutil.rmtree(os.path.join(self.rr, "state"))
        lock = os.path.join(self.rr, "slots", "0")
        open(lock, "a").close()
        self.hold(lock)
        self.mac_prune(75, RD_DOCKER_SOCK=sock)
        self.assertEqual({c.split(" ", 1)[1] for c in self.docker_calls(log)}, {"info"})     # asked, not touched

    def test_mac_disk_fine_only_the_normal_docker_pass(self):
        sock, log = self.fake_docker()
        self.mac_prune(0, RD_DOCKER_SOCK=sock)
        calls = " | ".join(self.docker_calls(log))
        self.assertIn("image prune -a -f --filter until=72h --filter label!=rdocker.keep", calls)
        self.assertNotIn("volume prune", calls)
        self.assertNotIn("until=10m", calls)

    # a fake docker over a JSON table of images and containers: answers what pin_keep_images reads, applies
    # its container create / rm to the table, and logs every call
    FAKE_DOCKER_TABLE = r"""#!/usr/bin/python3 -I
import json, os, sys
p = os.environ["FAKE_TABLE"]
st = json.load(open(p))
a = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write(" ".join(a) + "\n")
imgs, cons = st["images"], st["containers"]
def save():
    json.dump(st, open(p, "w"))
if a[:2] == ["image", "ls"]:
    repo = a[-1]
    print("\n".join("%s %s" % (r, i["id"]) for i in imgs for r in i["refs"] if r.rsplit(":", 1)[0] == repo))
elif a[:2] == ["container", "inspect"]:
    c = [c for c in cons if c["name"] == a[-1]]
    if not c:
        sys.exit(1)
    print("%s|%s|%s|" % (c[0]["id"], c[0]["image"], c[0].get("labels", {}).get("rdocker.pin", "")))
elif a[:2] == ["container", "rm"]:
    st["containers"] = [c for c in cons if c["id"] != a[2]]
    save()
elif a[:2] == ["container", "create"]:
    name = a[a.index("--name") + 1]
    if any(c["name"] == name for c in cons):
        sys.exit(1)
    labels = dict(a[i + 1].split("=", 1) for i in range(len(a)) if a[i] == "--label")
    iid = [i["id"] for i in imgs if a[-1] in i["refs"]][0]
    cons.append(dict(id="cid-" + name, name=name, image=iid, labels=labels))
    save()
"""

    def pin(self, images, containers=(), **env):
        import json
        bin_ = os.path.join(self.tmp, "fakebin")
        os.makedirs(bin_, exist_ok=True)
        p = os.path.join(bin_, "docker")
        with open(p, "w") as f:
            f.write(self.FAKE_DOCKER_TABLE)
        os.chmod(p, 0o755)
        table, log = os.path.join(self.tmp, "table.json"), os.path.join(self.tmp, "dlog")
        if images is not None:
            with open(table, "w") as f:
                json.dump({"images": images, "containers": list(containers)}, f)
        os.path.exists(log) and os.unlink(log)
        e = rdmods.child_env(self.tmp, bin_, RD_CONF=self.conf(), RD_RR_ROOT=self.rr, FAKE_TABLE=table,
                             FAKE_LOG=log, **env)
        e["PATH"] = bin_ + ":" + e["PATH"]
        r = subprocess.run(["/bin/bash", "-c", '. "$0" --source; pin_keep_images; echo "rc=$?"', TUNE], env=e,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.last_out = r.stdout
        with open(table) as f:
            st = json.load(f)
        calls = read(log).splitlines() if os.path.exists(log) else []
        return {c["name"]: (c["image"], c.get("labels", {})) for c in st["containers"]}, calls, st

    def test_db_images_are_pinned_so_dockers_own_prune_keeps_them(self):
        """2026-11-24: `image prune -a --filter until=72h` tests the BUILD date, so postgres:17 (two weeks
        old upstream) went at every prune and every next DB job re-pulled ~450 MB. A stopped pin container
        per DB image makes docker's own prune keep it."""
        imgs = [dict(id="sha256:pg17", refs=["postgres:17"]), dict(id="sha256:pg16", refs=["postgres:16-alpine"]),
                dict(id="sha256:node", refs=["node:20"]), dict(id="sha256:dig", refs=["postgres:<none>"])]
        other = dict(id="c-other", name="someones-app", image="sha256:node", labels={})
        cons, calls, _ = self.pin(imgs, [other])
        self.assertEqual(cons["rd-pin-postgres-17"], ("sha256:pg17", {"rdocker.keep": "1", "rdocker.pin": "postgres:17"}))
        self.assertEqual(cons["rd-pin-postgres-16-alpine"][0], "sha256:pg16")
        self.assertEqual(sorted(cons), ["rd-pin-postgres-16-alpine", "rd-pin-postgres-17", "someones-app"])
        create = [c for c in calls if c.startswith("container create")]
        self.assertTrue(all("--pull never --network none" in c for c in create), create)
        self.assertIn("rc=0", self.last_out)
        # again: nothing to do (no create, no rm)
        cons2, calls, _ = self.pin(None)
        self.assertEqual(cons2, cons)
        self.assertFalse([c for c in calls if c.startswith(("container create", "container rm"))], calls)

    def test_a_moved_tag_is_repinned_and_a_foreign_container_is_never_touched(self):
        imgs = [dict(id="sha256:new17", refs=["postgres:17"]), dict(id="sha256:old17", refs=[]),
                dict(id="sha256:pg16", refs=["postgres:16"]), dict(id="sha256:pg15", refs=["postgres:15"])]
        ours = dict(id="c-ours", name="rd-pin-postgres-17", image="sha256:old17",
                    labels={"rdocker.keep": "1", "rdocker.pin": "postgres:17"})
        squat = dict(id="c-squat", name="rd-pin-postgres-16", image="sha256:x", labels={"rdocker.pin": "something-else"})
        padded = dict(id="c-pad", name="rd-pin-postgres-15", image="sha256:y", labels={"rdocker.pin": " postgres:15 "})
        cons, calls, _ = self.pin(imgs, [ours, squat, padded])
        self.assertEqual(cons["rd-pin-postgres-17"][0], "sha256:new17")       # the old image is now prunable
        self.assertEqual(cons["rd-pin-postgres-16"], ("sha256:x", {"rdocker.pin": "something-else"}))
        self.assertEqual(cons["rd-pin-postgres-15"], ("sha256:y", {"rdocker.pin": " postgres:15 "}))   # not ours
        self.assertIn("container rm c-ours", calls)                           # by the id it checked
        self.assertFalse([c for c in calls if c.startswith("container rm") and c != "container rm c-ours"], calls)
        # the squatted name leaves postgres:16 unpinned: status 1, so the caller skips the image prune
        self.assertIn("rc=1", self.last_out)
        self.assertIn("rd-tune: pin postgres:16: the name rd-pin-postgres-16 is taken", self.last_out)

    def test_keep_image_repos_is_configurable(self):
        imgs = [dict(id="sha256:pg", refs=["postgres:17"]), dict(id="sha256:r", refs=["redis:7"])]
        cons, _calls, _ = self.pin(imgs, KEEP_IMAGE_REPOS="redis")
        self.assertEqual(sorted(cons), ["rd-pin-redis-7"])

    def test_no_image_prune_when_a_pin_cannot_be_made(self):
        sock, log = self.fake_docker()
        fake = os.path.join(self.bin, "docker")            # every call logs; `container create` fails
        src = read(fake).replace("exit 0\n", '[ "$1 $2" = "container create" ] && exit 1\n'
                                 '[ "$1 $2" = "image ls" ] && echo "postgres:17 sha256:pg"\nexit 0\n')
        with open(fake, "w") as f:
            f.write(src)
        self.mac_prune(0, RD_DOCKER_SOCK=sock)
        calls = " | ".join(self.docker_calls(log))
        self.assertIn("container create", calls)
        self.assertIn("container prune", calls)
        self.assertNotIn("image prune", calls)

    def test_pins_are_made_before_the_prunes(self):
        sock, log = self.fake_docker()
        self.mac_prune(0, RD_DOCKER_SOCK=sock)
        calls = self.docker_calls(log)
        pin = [i for i, c in enumerate(calls) if " image ls " in c and c.endswith(" postgres")]
        prune = [i for i, c in enumerate(calls) if " prune " in c]
        self.assertTrue(pin and prune and max(pin) < min(prune), calls)

    def test_bench_writes_speed_relative_to_reference(self):
        node = os.path.join(self.bin, "node")
        with open(node, "w") as f:
            f.write("#!/bin/sh\necho '2.0 1200000'\n")        # 1.2M steps in 2 s = 0.6M/s, ref 1.2M/s
        os.chmod(node, 0o755)
        r = self.tune("bench", RD_BENCH_REF="1200000")
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "0.50"), r.stderr)
        self.assertEqual(read(os.path.join(self.tmp, "rr", "speed")).strip(), "0.50")

    def test_bench_piped_over_ssh_finds_mise_node_and_keeps_rr_private(self):
        """A Mac worker: `ssh <alias> /bin/bash -s bench < rd-tune.sh` (rd_fleet.bench_cmd), no getent,
        node only via `mise which node`. The fake node drains stdin first: had it inherited the piped
        script, the rest of rd-tune.sh would vanish and nothing would be written."""
        tools = os.path.join(self.tmp, "mise-node")
        os.makedirs(tools)
        node = os.path.join(tools, "node")
        with open(node, "w") as f:
            f.write("#!/bin/sh\ncat >/dev/null\necho '1.0 1200000'\n")
        mise = os.path.join(self.bin, "mise")
        with open(mise, "w") as f:
            f.write("#!/bin/sh\n[ \"$1 $2\" = 'which node' ] && echo %s\n" % node)
        for p in (node, mise):
            os.chmod(p, 0o755)
        home = os.path.join(self.tmp, "mac-rd-home")        # a fresh worker: no ~/rr yet
        os.makedirs(home)
        env = rdmods.child_env(home, self.bin, RD_BENCH_REF="1200000", RD_CONF="/nonexistent", RD_MISE=mise)
        with open(TUNE) as f:
            r = subprocess.run(["/bin/bash", "-s", "bench"], stdin=f, capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "1.00"), r.stderr)
        self.assertNotIn("getent", r.stderr)
        self.assertEqual(read(os.path.join(home, "rr", "speed")).strip(), "1.00")
        self.assertEqual(os.stat(os.path.join(home, "rr")).st_mode & 0o777, 0o700)

    def test_bench_without_node_fails_loudly(self):
        r = self.tune("bench", RD_MISE="/nonexistent")       # never this Mac's own mise
        self.assertEqual(r.returncode, 1)
        self.assertIn("node not found", r.stderr)

    def test_units_exist_and_timer_is_30s(self):
        self.assertIn("OnUnitActiveSec=30", read(os.path.join(SERVER, "rd-tune.timer")))
        self.assertIn("ExecStart=/usr/local/bin/rd-tune", read(os.path.join(SERVER, "rd-tune.service")))


    def store(self, slug, age_s, pushed_s=None):
        """A repo's bare store as the client's push leaves it: refs/rrun changes at every push."""
        g = os.path.join(self.rr, "git", slug + ".git")
        for d in ("objects/pack", "refs/rrun"):
            os.makedirs(os.path.join(g, d))
        for root, _, _ in os.walk(g, topdown=False):
            os.utime(root, (time.time() - age_s,) * 2)
        if pushed_s is not None:
            os.utime(os.path.join(g, "refs", "rrun"), (time.time() - pushed_s,) * 2)
        return g

    def test_prune_removes_a_day_old_git_store_only_without_a_mirror_or_a_run(self):
        idle, pushed = self.store("idle", 2 * 86400), self.store("pushed", 2 * 86400, pushed_s=60)
        mirrored, running = self.store("mirrored", 2 * 86400), self.store("running", 2 * 86400)
        half_day = self.store("halfday", 43200)
        self.mirror(0, 3600, slug="mirrored")
        self.who(0, self.sleeper(), self.WT[1], slug="running")
        r = self.prune()
        self.assertEqual(self.exists(idle, pushed, mirrored, running, half_day), (False, True, True, True, True), r.stdout)
        self.assertIn("rd-tune: prune rm git store idle.git (unused 1d", r.stdout)

    def test_low_disk_takes_git_stores_older_than_a_runs_longest_wait_before_a_mirror(self):
        idle, waiting = self.store("idle", 8 * 3600), self.store("waiting", 5 * 3600)
        mirror = self.mirror(0, 7200)
        df = os.path.join(self.bin, "store-df")                        # low until the idle store is gone
        with open(df, "w") as f:
            f.write("#!/bin/sh\necho head\n[ -d \"$1/git/idle.git\" ] && free=10 || free=50\n"
                    "echo \"fs 104857600 0 $((free * 1048576)) 0% /\"\n")
        os.chmod(df, 0o755)
        r = self.tune(RD_DF_CMD=df)
        self.assertEqual(self.exists(idle, waiting, mirror), (False, True, True), r.stdout)

    def waiter(self, pid, text):
        d = os.path.join(self.rr, "wait")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, str(pid)), "w") as f:
            f.write(text)

    def stores_df(self, need):
        """RD_DF_CMD: low until `need` of the git stores are gone."""
        p, gone = os.path.join(self.bin, "stores-df"), len(os.listdir(os.path.join(self.rr, "git"))) - need
        with open(p, "w") as f:
            f.write("#!/bin/sh\necho head\n[ $(/bin/ls \"$1/git\" | /usr/bin/wc -l) -gt %d ] && free=10 || free=50\n"
                    "echo \"fs 104857600 0 $((free * 1048576)) 0%% /\"\n" % gone)
        os.chmod(p, 0o755)
        return p

    def test_low_disk_takes_the_longest_idle_git_stores_no_waiting_run_needs_until_there_is_room(self):
        oldest, older = self.store("oldest", 5 * 3600), self.store("older", 4 * 3600)
        newer, pushed = self.store("newer", 3 * 3600), self.store("pushed", 3 * 3600, pushed_s=1800)
        self.waiter(self.sleeper(), "%.3f guess=12.0 repo=oldest\n" % (time.time() - 5 * 3600))
        self.waiter(999999, "1.0 repo=older\n")                         # its run is gone
        r = self.tune(RD_DF_CMD=self.stores_df(1))
        self.assertEqual(self.exists(oldest, older, newer, pushed), (True, False, True, True), r.stdout)
        r = self.tune(RD_DF_CMD=self.stores_df(3))
        self.assertEqual(self.exists(oldest, newer, pushed), (True, False, True), r.stdout)

    def test_a_waiting_run_that_does_not_name_its_repo_keeps_every_store_it_could_still_need(self):
        idle, maybe = self.store("idle", 8 * 3600), self.store("maybe", 5 * 3600)
        self.waiter(self.sleeper(), "%.3f guess=12.0\n" % time.time())
        r = self.tune(RD_DF_CMD=self.stores_df(2))
        self.assertEqual(self.exists(idle, maybe), (False, True), r.stdout)

    def test_a_named_waiting_run_keeps_its_store_however_long_it_waits(self):
        store = self.store("waiting", 30 * 3600)
        self.waiter(self.sleeper(), "%.3f browser repo=waiting\n" % time.time())
        r = self.prune()
        self.assertTrue(os.path.exists(store), r.stdout)

    def test_a_held_slot_with_garbled_who_protects_every_git_store(self):
        idle = self.store("idle", 2 * 86400)
        lock = os.path.join(self.rr, "slots", "0")
        open(lock, "a").close()
        self.hold(lock)
        with open(lock + ".who", "w") as f:
            f.write("garbage\n")
        self.prune()
        self.assertTrue(os.path.exists(idle))

    def test_prune_evicts_old_w2_mirrors_like_w(self):
        old = self.mirror(0, 4 * 86400)
        w2 = os.path.join(self.rr, "w2", os.path.basename(old))
        os.makedirs(os.path.dirname(w2))
        os.rename(old, w2)
        os.utime(w2, (time.time() - 4 * 86400,) * 2)
        new = self.entry("w2", "repo-" + self.WT[1], 0)
        self.prune()
        self.assertEqual(self.exists(w2, new), (False, True))

    def test_prune_sweeps_detached_run_spools_never_a_live_one(self):
        """rr_runner.pl's spool (detached runs): 10 min after a result, 1 h after the last change,
        never while a keeper holds <id>.lock - also when no run ends to sweep it (2026-11-11)."""
        import fcntl
        import uuid
        d = os.path.join(self.rr, "spool")
        os.makedirs(d)
        now = time.time()
        ids = {k: str(uuid.uuid4()) for k in ("old", "ended", "fresh", "live", "held", "side", "side_new")}
        exts = {"held": ("out", "err", "rc"), "side": ("st", "zz.tmp"), "side_new": ("st",)}
        for k, rid in ids.items():
            for ext in exts.get(k, ("out", "err", "lock") + (("rc",) if k in ("ended", "fresh") else ())):
                path = os.path.join(d, "%s.%s" % (rid, ext))
                open(path, "w").close()
                age = {"old": 7200, "ended": 900, "fresh": 60, "live": 7200, "held": 7200, "side": 7200,
                       "side_new": 60}[k]
                if k == "held" and ext == "rc":
                    age = -1800                     # future-dated: its client may still come back
                os.utime(path, (now - age, now - age))
        lk = open(os.path.join(d, ids["live"] + ".lock"))
        fcntl.flock(lk, fcntl.LOCK_EX)
        self.addCleanup(lk.close)
        self.prune()
        self.assertEqual(set(n.split(".")[0] for n in os.listdir(d)),
                         {ids["fresh"], ids["live"], ids["held"], ids["side_new"]})

    def test_prune_sweeps_this_accounts_day_old_tmp_entries_never_a_used_one(self):
        """Jobs leave test fixtures and tool folders in /tmp: dell1 held 1,413 such entries (5 GB) and
        trialvm filled to 96 % (2026-12-24). Gone once unchanged for a day, inside too."""
        t = os.path.join(self.tmp, "fake-tmp")
        os.makedirs(t)
        old = time.time() - 2 * 86400

        def make(name, is_dir=True, inner_age=None):
            p = os.path.join(t, name)
            if is_dir:
                os.makedirs(os.path.join(p, "sub"))
                f = os.path.join(p, "sub", "x")
                open(f, "w").close()
                a = time.time() - inner_age if inner_age is not None else old
                os.utime(f, (a, a))
                os.utime(os.path.join(p, "sub"), (old, old))
            else:
                open(p, "w").close()
            os.utime(p, (old, old))
            return p

        fixture, log = make("summit-full-stop-fixture-1"), make("m1-tsc.log", is_dir=False)
        in_use = make("vite-abc", inner_age=60)              # a file inside changed a minute ago
        cache = make("node-compile-cache")
        fresh = os.path.join(t, "fresh-dir")
        os.makedirs(fresh)
        r = self.prune(RD_TMP_ROOT=t)
        self.assertEqual(self.exists(fixture, log, in_use, cache, fresh), (False, False, True, True, True))
        self.assertIn("prune rm 2 temp entries", r.stdout)
        shutil.rmtree(os.path.join(self.tmp, "st"))          # past the 30-min cooldown
        mac_left = make("printer-e8Y691")
        self.prune(RD_TMP_ROOT=t, RD_OS="Darwin")            # a Mac: macOS cleans its own temp folders
        self.assertTrue(os.path.exists(mac_left))

    def locked_mac(self, free_gb, lock=True):
        """~/rr has room under its quota; the Mac's own disk has free_gb plus 10 GB per mirror that is gone."""
        df = os.path.join(self.bin, "mac-df")
        with open(df, "w") as f:
            f.write("#!/bin/sh\necho 'Filesystem 1024-blocks Used Available Capacity Mounted on'\n"
                    'if [ "$1" = "%s" ]; then echo "fake 104857600 0 94371840 0%% /rr"; exit; fi\n'
                    'n=$(ls "%s/w" | grep -c .)\n'
                    'echo "fake 209715200 0 $(( (%d + 10 * (3 - n)) * 1048576 )) 0%% /"\n' % (self.rr, self.rr, free_gb))
        os.chmod(df, 0o755)
        guard = os.path.join(self.tmp, "rd-confined")
        if lock:
            open(guard, "w").close()
        return dict(RD_DF_CMD=df, RD_LOCK=guard, RD_OS="Darwin")

    def test_a_locked_mac_prunes_before_its_own_disk_refuses_jobs(self):
        # rd-confined refuses under 15 GB free: start under 20, stop at 25, the least recently used first
        ms = [self.mirror(i, (i + 1) * 3600) for i in range(3)]
        self.assertEqual(self.tune("prune", **self.locked_mac(21)).returncode, 0)
        self.assertEqual(self.exists(*ms), (True, True, True))
        r = self.tune("prune", **self.locked_mac(16))
        self.assertEqual(self.exists(*ms), (True, True, False), r.stdout + r.stderr)

    def test_a_mac_that_is_not_locked_looks_at_rr_only(self):
        ms = [self.mirror(i, (i + 1) * 3600) for i in range(3)]
        self.tune("prune", **self.locked_mac(5, lock=False))
        self.assertEqual(self.exists(*ms), (True, True, True))

    def test_a_locked_mac_clears_old_job_temp_files_only(self):
        d = os.path.join(self.rr, "jobtmp")
        old, used = os.path.join(d, "old"), os.path.join(d, "used")
        for p in (old, used):
            os.makedirs(p)
            open(os.path.join(p, "x"), "w").close()
        t = time.time() - 3 * 86400
        for p in (os.path.join(old, "x"), old, used):
            os.utime(p, (t, t))
        r = self.tune("prune", **self.locked_mac(50))
        self.assertEqual(self.exists(old, used), (False, True), r.stdout + r.stderr)

if __name__ == "__main__":
    unittest.main()
