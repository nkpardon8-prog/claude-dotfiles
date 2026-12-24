"""The script a Windows PC pastes: complete, with the Linux half and the client keys inside."""
import base64
import importlib.util
import pathlib
import re
import subprocess
import tempfile
import unittest

SERVE = pathlib.Path(__file__).resolve().parents[1] / "server" / "windows" / "serve.py"
spec = importlib.util.spec_from_file_location("windows_serve", SERVE)
serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(serve)


class FinishedScript(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ssh = pathlib.Path(folder.name)
        (self.ssh / "rdocker_ed25519.pub").write_text("ssh-ed25519 AAAAPOOL pool\n")

    def test_the_pc_gets_its_name_and_a_linux_half_that_parses_and_holds_the_key(self):
        script = serve.finished_script("win2", self.ssh)
        self.assertIn("$Name = 'win2'", script)
        linux = base64.b64decode(re.search(r"\$LinuxSetup = '([^']+)'", script)[1]).decode()
        self.assertIn("\nssh-ed25519 AAAAPOOL pool\nK\n", linux)
        self.assertEqual(subprocess.run(["bash", "-n"], input=linux, text=True).returncode, 0)
        self.assertNotRegex(script + linux, r"@[A-Z_]+@")

    def test_no_client_key_or_a_name_that_could_break_out_is_refused(self):
        with self.assertRaises(SystemExit):
            serve.finished_script("win2'; x", self.ssh)
        (self.ssh / "rdocker_ed25519.pub").unlink()
        with self.assertRaises(SystemExit):
            serve.finished_script("win2", self.ssh)


if __name__ == "__main__":
    unittest.main()
