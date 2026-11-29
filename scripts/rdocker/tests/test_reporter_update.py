"""rd_reporter: the carrier that brings each machine's fleet reporter to the dotfiles VERSION (the install
itself is rd-reporter.mjs --install-self, tested in reporter/tests/install.test.mjs). Here: result parsing,
what counts as behind, the hourly due check, update_all's fan-out with a fake ssh, and the real worker-side
shell script (REMOTE_SH) run locally against a temp home."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
from rdmods import MODULES  # noqa: E402

rd_common, rd_reporter, rd_setup = (next(m for m in MODULES if m.__name__ == n)
                                    for n in ("rd_common", "rd_reporter", "rd_setup"))
NODE = shutil.which("node")
with open(rd_reporter.SRC) as _f:
    WANT = next(line.split("'")[1] for line in _f if line.startswith("export const VERSION = '"))


def node_ok():
    if not NODE:
        return False
    out = subprocess.run([NODE, "--version"], capture_output=True, text=True, timeout=10).stdout
    return int(out.strip().lstrip("v").split(".")[0] or 0) >= 22


def mark(**r):
    return rd_reporter.MARK + json.dumps(r)


class Parse(unittest.TestCase):
    def test_last_mark_line_wins_noise_ignored(self):
        out = "motd\n%s\nmore noise\n" % mark(status="installed", want=WANT, have="1.2.0")
        self.assertEqual(rd_reporter.parse_result(out), {"status": "installed", "want": WANT, "have": "1.2.0"})
        self.assertIsNone(rd_reporter.parse_result("RDR-INSTALL {not json"))
        self.assertIsNone(rd_reporter.parse_result("RDR-INSTALL [1]"))

    def test_no_mark_is_unreachable_on_ssh_255_else_failed(self):
        self.assertEqual(rd_reporter.result_of(255, "", "ssh: connect timed out")["status"], "unreachable")
        r = rd_reporter.result_of(65, "", "stage is not a private folder\n")
        self.assertEqual(r["status"], "failed")
        self.assertIn("stage is not a private folder", r["why"])


class Behind(unittest.TestCase):
    def test_problems_name_each_lagging_reporter_only(self):
        res = {
            "hp": {"status": "installed", "want": WANT, "have": "1.8.0"},
            "mini-a": {"status": "current", "want": WANT, "have": WANT},
            "laptop": {"status": "rolled-back", "want": WANT, "have": "1.2.0", "why": "no new reporter process within 20 s"},
            "mini-b": {"status": "throttled", "want": WANT, "have": "1.2.0"},
            "ethanair": {"status": "unreachable", "why": "rc=255"},
            "airm4": {"status": "none", "want": WANT, "others": [
                {"user": "omid", "pid": 1, "kind": "stats", "version": WANT, "current": True}]},
            "nickmbp": {"status": "none", "want": WANT, "others": [
                {"user": "nick", "pid": 2, "kind": None, "version": None, "current": False},
                {"user": "eve", "pid": 3, "kind": "ctl", "version": "1.8.0", "current": False}]},
        }
        p = rd_reporter.problems(res)
        self.assertEqual(len(p), 4, p)
        self.assertTrue(p[0].startswith("laptop: reporter 1.2.0, update rolled-back (no new reporter"))
        self.assertTrue(p[1].startswith("mini-b: reporter 1.2.0, update throttled"))
        self.assertIn("nick's reporter is older than 1.8.1", p[2])
        self.assertIn("share-control-remote.sh <workspace> owner|helper nickmbp", p[2])
        self.assertIn("eve's reporter is 1.8.0", p[3])
        self.assertIn("<workspace> helper nickmbp", p[3])
        self.assertEqual(rd_reporter.problems({k: res[k] for k in ("hp", "mini-a", "airm4", "ethanair")}), [])

    def test_summary_groups_machines_by_installed_version(self):
        s = rd_reporter.summary({
            "hp": {"status": "installed", "want": WANT, "have": "1.8.0"},
            "local": {"status": "current", "want": WANT, "have": WANT},
            "mini-a": {"status": "newer", "want": WANT, "have": "9.0.0"},
            "airm4": {"status": "none"},
            "ethanair": {"status": "unreachable"}})
        self.assertEqual(s, "%s: hp, local; 9.0.0: mini-a; none: airm4; unreachable: ethanair" % WANT)

    def test_update_due_hourly_from_the_state_ts(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        p = os.path.join(d, "s.json")
        self.assertTrue(rd_reporter.update_due(1000.0, p))
        rd_common.save_json(p, {"ts": 1000.0})
        self.assertFalse(rd_reporter.update_due(1000.0 + rd_reporter.EVERY_S - 1, p))
        self.assertTrue(rd_reporter.update_due(1000.0 + rd_reporter.EVERY_S, p))
        self.assertTrue(rd_reporter.update_due(999.0 - 5, p))        # clock went back: never stuck
        for odd in (10 ** 400, "x", "1000", None, [1], True):
            rd_common.save_json(p, {"ts": odd})
            self.assertTrue(rd_reporter.update_due(1000.0, p))


class UpdateAll(unittest.TestCase):
    FLEET = [
        {"name": "hp", "alias": "rd-hp", "roles": ["home", "worker"], "enabled": True},
        {"name": "nickmbp", "alias": "rd-nickmbp", "roles": ["worker"], "enabled": True},
        {"name": "off", "alias": "rd-off", "roles": ["worker"], "enabled": False},
        {"name": "air", "alias": "", "roles": ["agent"], "enabled": True},
    ]

    def setUp(self):
        for p in (rd_reporter.STATE_PATH, rd_common.ATTENTION_PATH):
            if os.path.exists(p):
                os.unlink(p)

    def run_with(self, replies):
        calls = []

        def run(cmd, timeout=30, input_=None):
            calls.append((cmd, input_))
            key = "local" if cmd[0] != "ssh" else cmd[cmd.index("ConnectTimeout=8") + 1]
            return replies[key]
        with mock.patch.object(rd_reporter, "find_node", lambda: "/fake/node"), \
                mock.patch.object(rd_common, "log", lambda *a, **k: None):
            res = rd_reporter.update_all(run=run, fleet=[dict(m) for m in self.FLEET], now=5000.0)
        return res, calls

    def test_local_then_each_enabled_worker_with_the_file_on_stdin(self):
        with open(rd_reporter.SRC, "rb") as f:
            data = f.read()
        res, calls = self.run_with({
            "local": (0, mark(status="current", want=WANT, have=WANT), ""),
            "rd-hp": (0, mark(status="installed", want=WANT, have="1.8.0"), ""),
            "rd-nickmbp": (0, mark(status="none", want=WANT, others=[
                {"user": "nick", "pid": 2, "kind": "stats", "version": "1.8.0", "current": False}]), "")})
        self.assertEqual(calls[0][0], ["/fake/node", rd_reporter.SRC, "--install-self"])
        ssh = sorted((c[0][c[0].index("ConnectTimeout=8") + 1], c[0][-1], c[1]) for c in calls[1:])
        self.assertEqual([s[0] for s in ssh], ["rd-hp", "rd-nickmbp"])        # never a disabled one
        for _, remote, stdin in ssh:
            self.assertEqual(remote, rd_reporter.remote_command())
            self.assertEqual(stdin, data)
        self.assertEqual(set(res), {"local", "hp", "nickmbp"})
        st = rd_common.load_json(rd_reporter.STATE_PATH, {})
        self.assertEqual(st["ts"], 5000.0)
        self.assertEqual(st["results"]["hp"]["status"], "installed")
        items = rd_common.attention_items()
        self.assertEqual([i["key"] for i in items], [rd_reporter.ATTENTION])
        self.assertIn("nickmbp: nick's reporter is 1.8.0", items[0]["msg"])
        ok, label, detail = rd_setup.reporter_row(5000.0)
        self.assertTrue(ok)
        self.assertIn("%s: hp, local" % WANT, detail)

    def test_all_current_clears_the_attention_item(self):
        rd_common.attention_set(rd_reporter.ATTENTION, "old")
        cur = (0, mark(status="current", want=WANT, have=WANT), "")
        self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (255, "", "timeout")})
        self.assertEqual(rd_common.attention_items(), [])
        report = rd_setup.reporter_report(rd_common.load_json(rd_reporter.STATE_PATH, {})["results"])
        self.assertIn("all reporters current", report)

    def test_an_unreachable_machine_keeps_its_last_known_other_reporters(self):
        lag = [{"user": "nick", "pid": 2, "kind": "stats", "version": "1.8.0", "current": False}]
        cur = (0, mark(status="current", want=WANT, have=WANT), "")
        self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (0, mark(status="none", want=WANT, others=lag), "")})
        res, _ = self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (255, "", "ssh: timed out")})
        self.assertEqual(res["nickmbp"]["status"], "unreachable")
        self.assertEqual(res["nickmbp"]["others"], lag)
        self.assertIn("nick's reporter is 1.8.0", rd_common.attention_items()[0]["msg"])

    def test_busy_or_failed_results_keep_the_last_inventory_an_empty_one_clears_it(self):
        lag = [{"user": "nick", "pid": 2, "kind": "stats", "version": "1.8.0", "current": False}]
        cur = (0, mark(status="current", want=WANT, have=WANT), "")
        self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (0, mark(status="none", want=WANT, others=lag), "")})
        res, _ = self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (0, mark(status="busy"), "")})
        self.assertEqual(res["nickmbp"]["others"], lag)
        res, _ = self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (124, "", "timed out")})
        self.assertEqual(res["nickmbp"]["others"], lag)
        res, _ = self.run_with({"local": cur, "rd-hp": cur, "rd-nickmbp": (0, mark(status="none", want=WANT, others=[]), "")})
        self.assertEqual(res["nickmbp"]["others"], [])
        self.assertEqual(rd_common.attention_items(), [])

    def test_the_local_installer_inherits_the_locked_fd(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        with open(os.path.join(d, "l"), "a") as fh:
            rc, out, _ = rd_reporter.run_holding(
                [sys.executable, "-c", "import os; os.fstat(%d); print('held')" % fh.fileno()], fh.fileno(), 30)
        self.assertEqual((rc, out.strip()), (0, "held"))

    def test_force_reaches_both_carriers(self):
        self.assertTrue(rd_reporter.remote_command(force=True).endswith(" rdr --force"))
        calls = []
        with mock.patch.object(rd_reporter, "find_node", lambda: "/fake/node"):
            rd_reporter.update_local(True, run=lambda cmd, timeout=30, input_=None: calls.append(cmd) or (0, "", ""))
        self.assertEqual(calls[0][-1], "--force")


@unittest.skipUnless(node_ok(), "node 22+ not installed")
class RemoteScript(unittest.TestCase):
    """REMOTE_SH as the worker runs it (sh -c, the file on stdin), here against a temp home with no reporter
    process running (so nothing is restarted)."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="rdr-", dir="/tmp")
        self.addCleanup(shutil.rmtree, self.home, True)
        self.dir = os.path.join(self.home, ".local/share/rdocker/reporter")
        os.makedirs(self.dir)
        self.mjs = os.path.join(self.dir, "rd-reporter.mjs")
        self.old = "export const VERSION = '1.0.0';\n"
        with open(self.mjs, "w") as f:
            f.write(self.old)

    def remote(self, *args):
        with open(rd_reporter.SRC, "rb") as f:
            data = f.read()
        env = rdmods.child_env(self.home, os.path.dirname(NODE))
        return subprocess.run(["sh", "-c", rd_reporter.REMOTE_SH, "rdr", *args], input=data, capture_output=True,
                              env=env, timeout=120)

    def test_installs_the_shipped_file_and_keeps_a_bak(self):
        p = self.remote()
        r = rd_reporter.parse_result(p.stdout.decode())
        self.assertIsNotNone(r, p.stderr.decode())
        self.assertEqual((r["status"], r["have"], r["want"], r["running"]), ("installed", "1.0.0", WANT, False))
        self.assertIsInstance(r["others"], list)
        with open(rd_reporter.SRC, "rb") as a, open(self.mjs, "rb") as b:
            self.assertEqual(a.read(), b.read())
        with open(self.mjs + ".bak") as f:
            self.assertEqual(f.read(), self.old)
        stage = os.path.join(self.home, ".local/state/rdocker/reporter-stage")
        self.assertEqual(os.stat(stage).st_mode & 0o777, 0o700)
        self.assertEqual(os.listdir(stage), [])          # each run's own folder is gone
        again = rd_reporter.parse_result(self.remote().stdout.decode())
        self.assertEqual(again["status"], "current")

    def test_busy_while_another_client_holds_the_install_lock(self):
        import fcntl
        lock = os.path.join(self.home, rd_reporter.LOCK_REL)
        os.makedirs(os.path.dirname(lock), exist_ok=True)
        with open(lock, "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            r = rd_reporter.parse_result(self.remote().stdout.decode())
            self.assertEqual(r, {"status": "busy"})
            with mock.patch.object(rd_reporter, "find_node", lambda: "/fake/node"), \
                    mock.patch.object(rd_common, "HOME", self.home):
                self.assertEqual(rd_reporter.update_local(run=lambda *a, **k: self.fail("ran unlocked")),
                                 {"status": "busy"})
        with open(self.mjs) as f:
            self.assertEqual(f.read(), self.old)
        self.assertEqual(rd_reporter.parse_result(self.remote().stdout.decode())["status"], "installed")

    def test_refuses_a_linked_stage_folder(self):
        os.makedirs(os.path.join(self.home, ".local/state/rdocker"))
        elsewhere = tempfile.mkdtemp(dir="/tmp")
        self.addCleanup(shutil.rmtree, elsewhere, True)
        os.symlink(elsewhere, os.path.join(self.home, ".local/state/rdocker/reporter-stage"))
        p = self.remote()
        self.assertEqual(p.returncode, 65)
        self.assertIsNone(rd_reporter.parse_result(p.stdout.decode()))
        self.assertEqual(os.listdir(elsewhere), [])
        with open(self.mjs) as f:
            self.assertEqual(f.read(), self.old)


if __name__ == "__main__":
    unittest.main()
