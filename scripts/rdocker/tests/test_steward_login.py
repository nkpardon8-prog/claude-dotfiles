"""share/rd-steward-login-mac.sh against a real sshd on this Mac's loopback, as the user who runs the tests."""
import getpass, os, socket, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "..", "share", "rd-steward-login-mac.sh")
LAUNCHCTL = """#!/bin/sh
if [ "$1" = bootout ]; then [ ! -f "$RD_STEWARD_DIR/sshd.pid" ] || kill "$(cat "$RD_STEWARD_DIR/sshd.pid")"; exit 0; fi
[ -n "$NO_START" ] || /usr/sbin/sshd -f "$RD_STEWARD_DIR/sshd_config"
"""


@unittest.skipUnless(sys.platform == "darwin", "a Mac script")
class StewardLogin(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.t = os.path.realpath(t.name)
        for d in ("bin", "daemons"):
            os.mkdir(os.path.join(self.t, d))
        with open(self.p("bin", "launchctl"), "w") as f:
            f.write(LAUNCHCTL)
        os.chmod(self.p("bin", "launchctl"), 0o755)
        with open(self.p("pool.conf"), "w") as f:
            f.write("Port 2222\nListenAddress 127.0.0.1\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = str(s.getsockname()[1])
        self.env = dict(os.environ, PATH=self.p("bin") + ":" + os.environ["PATH"], RD_STEWARD_DIR=self.p("login"),
                        RD_STEWARD_USER=getpass.getuser(), RD_STEWARD_PORT=self.port, NO_START="",
                        RD_STEWARD_POOL_CONF=self.p("pool.conf"), RD_STEWARD_DAEMONS=self.p("daemons"))
        self.addCleanup(self.run_script, "off")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.p("mine")], check=True)
        with open(self.p("mine.pub")) as f:
            self.key = " ".join(f.read().split()[:2])

    def p(self, *a):
        return os.path.join(self.t, *a)

    def run_script(self, *a, **env):
        return subprocess.run(["sh", SCRIPT, *a], env=dict(self.env, **env), capture_output=True, text=True, timeout=60)

    def login(self):
        return subprocess.run(["ssh", "-F", "/dev/null", "-n", "-T", "-i", self.p("mine"), "-o", "IdentitiesOnly=yes",
                               "-o", "IdentityAgent=none", "-o", "BatchMode=yes", "-o", "UserKnownHostsFile=/dev/null",
                               "-o", "StrictHostKeyChecking=no", "-p", self.port, getpass.getuser() + "@127.0.0.1",
                               "echo in"], capture_output=True, text=True, timeout=20).stdout.strip()

    def left(self):
        return os.path.exists(self.p("login")), os.listdir(self.p("daemons"))

    def test_the_steward_gets_in_with_its_key_and_off_takes_it_away(self):
        r = self.run_script("127.0.0.1", self.key)
        self.assertIn("RD-STEWARD-LOGIN-OK", r.stdout, r.stdout + r.stderr)
        self.assertEqual(self.login(), "in")
        with open(self.p("login", "keys")) as f:
            self.assertEqual(len(f.read().splitlines()), 1)      # the self-check's key is gone
        self.assertIn("OFF", self.run_script("off").stdout)
        self.assertEqual((self.login(), self.left()), ("", (False, [])))

    def test_the_right_key_from_another_address_is_refused(self):
        self.assertIn("RD-STEWARD-LOGIN-OK", self.run_script("192.0.2.7", self.key).stdout)
        self.assertEqual(self.login(), "")

    def test_a_server_that_does_not_start_leaves_nothing_behind(self):
        r = self.run_script("127.0.0.1", self.key, NO_START="1")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("LOGIN-OK", r.stdout)
        self.assertEqual(self.left(), (False, []))

    def test_bad_input_changes_nothing(self):
        for a in (("127.0.0.1", "ssh-ed25519 x"), ('1.2.3.4",x', self.key), ("127.0.0.1", self.key + "\n" + self.key), ()):
            self.assertEqual(self.run_script(*a).returncode, 2, a)
            self.assertEqual(self.left(), (False, []))


if __name__ == "__main__":
    unittest.main()
