import json, os, subprocess, tempfile, unittest

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "worktree-park.sh")


def sh(*args, cwd=None, stdin=None):
    return subprocess.run(args, cwd=cwd, input=stdin, capture_output=True, text=True)


class WorktreePark(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = os.path.realpath(self.tmp.name)
        self.main, self.wt, self.other = (os.path.join(root, n) for n in ("main", "a wt", "other"))
        self.git("init", "-q", self.main, cwd=root)
        self.git("config", "user.email", "t@example.com", cwd=self.main)
        self.git("config", "user.name", "t", cwd=self.main)
        self.put(self.main, ".gitignore", "node_modules/\ntmp/\n.env\n")
        self.put(self.main, "CLAUDE.md", "rules\n")
        self.put(self.main, "src/app.ts", "one\n")
        self.put(self.main, "src/changed.ts", "one\n")
        self.git("add", "-A", cwd=self.main)
        self.git("commit", "-qm", "x", cwd=self.main)
        for path, branch in ((self.wt, "b1"), (self.other, "b2")):
            self.git("worktree", "add", "-q", "-b", branch, path, cwd=self.main)

    def git(self, *args, cwd):
        r = sh("git", *args, cwd=cwd)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def put(self, top, name, text):
        path = os.path.join(top, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def has(self, name, top=None):
        return os.path.exists(os.path.join(top or self.wt, name))

    def park(self):
        r = sh("bash", TOOL, "park", self.wt)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_park_keeps_everything_git_does_not_have(self):
        self.put(self.wt, "src/changed.ts", "my edit\n")
        self.put(self.wt, "new.ts", "untracked\n")
        self.put(self.wt, "tmp/notes.md", "notes\n")
        self.put(self.wt, ".env", "K=v\n")
        self.put(self.wt, "node_modules/p/i.js", "x\n")
        self.put(self.wt, "client/node_modules/p/i.js", "x\n")
        before = self.git("status", "--porcelain", cwd=self.wt)
        self.park()
        self.assertFalse(self.has("src/app.ts"))
        self.assertFalse(self.has("node_modules"))
        self.assertFalse(self.has("client/node_modules"))
        for name in ("CLAUDE.md", "new.ts", "tmp/notes.md", ".env", "PARKED.md"):
            self.assertTrue(self.has(name), name)
        with open(os.path.join(self.wt, "src/changed.ts")) as f:
            self.assertEqual(f.read(), "my edit\n")
        self.assertEqual(self.git("status", "--porcelain", cwd=self.wt), before)
        self.assertTrue(self.has("src/app.ts", self.other))
        self.assertTrue(self.has("src/app.ts", self.main))

    def test_opening_a_chat_brings_the_files_back(self):
        self.park()
        r = sh("bash", TOOL, "hook", stdin=json.dumps({"cwd": self.wt}))
        self.assertIn("files are back", r.stdout)
        self.assertTrue(self.has("src/app.ts"))
        self.assertFalse(self.has("PARKED.md"))
        self.assertEqual(self.git("status", "--porcelain", cwd=self.wt), "")
        self.assertEqual(self.git("branch", "--show-current", cwd=self.wt).strip(), "b1")
        self.assertEqual(sh("bash", TOOL, "hook", stdin=json.dumps({"cwd": self.wt})).stdout, "")

    def test_a_chat_elsewhere_is_silent_and_changes_nothing(self):
        self.park()
        for cwd in (self.main, self.other, "/"):
            self.assertEqual(sh("bash", TOOL, "hook", stdin=json.dumps({"cwd": cwd})).stdout, "")
        self.assertFalse(self.has("src/app.ts"))

    def test_refuses_what_must_stay(self):
        self.assertIn("SKIP", sh("bash", TOOL, "park", self.main).stdout)
        self.assertTrue(self.has("src/app.ts", self.main))
        self.put(self.wt, "KEEP", "")
        self.assertIn("KEEP", sh("bash", TOOL, "park", self.wt).stdout)
        os.remove(os.path.join(self.wt, "KEEP"))
        self.put(self.wt, "node_modules/p/i.js", "x\n")
        os.symlink(os.path.join(self.wt, "node_modules"), os.path.join(self.other, "node_modules"))
        self.assertIn("uses its packages", sh("bash", TOOL, "park", self.wt).stdout)
        os.remove(os.path.join(self.other, "node_modules"))
        user = subprocess.Popen(["sleep", "30"], cwd=self.wt)
        try:
            self.assertIn("in use", sh("bash", TOOL, "park", self.wt).stdout)
        finally:
            user.kill()
            user.wait()
        self.assertTrue(self.has("src/app.ts"))

    def refused(self, why):
        r = sh("bash", TOOL, "park", self.wt)
        self.assertIn(why, r.stdout)
        self.assertTrue(self.has("src/app.ts"))
        self.assertFalse(self.has("PARKED.md"))

    def test_refuses_a_worktree_with_hidden_local_edits(self):
        self.git("update-index", "--skip-worktree", "src/changed.ts", cwd=self.wt)
        self.put(self.wt, "src/changed.ts", "secret\n")
        self.refused("skip-worktree")
        self.assertIn("S src/changed.ts", self.git("ls-files", "-v", cwd=self.wt))

    def test_refuses_a_worktree_that_holds_another(self):
        inner = os.path.join(self.wt, "tmp")
        self.git("worktree", "add", "-q", "--detach", inner, cwd=self.main)
        self.put(inner, "node_modules/p/i.js", "x\n")
        self.refused("is inside it")
        self.assertTrue(self.has("node_modules/p/i.js", inner))

    def test_refuses_when_packages_are_linked_relatively(self):
        self.put(self.wt, "node_modules/p/i.js", "x\n")
        os.symlink("../a wt/node_modules", os.path.join(self.other, "node_modules"))
        self.refused("uses its packages")

    def test_a_worktree_moved_behind_a_link_is_never_read(self):
        """Folders moved to the external drive left a symlink at their old path; that drive stalled
        (2026-12-24) and every park hung listing them. Proof the link is not followed: its target holds
        a package link that would otherwise stop the park."""
        moved = os.path.join(os.path.dirname(self.main), "drive", "other")
        os.makedirs(os.path.dirname(moved))
        os.rename(self.other, moved)
        os.symlink(moved, self.other)
        self.put(self.wt, "node_modules/p/i.js", "x\n")
        os.makedirs(os.path.join(moved, "client"))
        os.symlink(os.path.join(self.wt, "node_modules"), os.path.join(moved, "client", "node_modules"))
        self.park()
        self.assertFalse(self.has("src/app.ts"))

    def test_a_worktree_registered_on_an_external_drive_is_never_read(self):
        """51 worktrees were registered directly under /Volumes/rd-temp (no link at the old path), so the
        link check alone still hung (2026-12-25). PARK_EXTERNAL stands in for /Volumes here; without it
        the same package link stops the park, which proves the skip is what lets it through."""
        ext = os.path.join(os.path.dirname(self.main), "ext")
        on_drive = os.path.join(ext, "wt3")
        os.makedirs(ext)
        self.git("worktree", "add", "-q", "-b", "b3", on_drive, cwd=self.main)
        self.put(self.wt, "node_modules/p/i.js", "x\n")
        os.symlink(os.path.join(self.wt, "node_modules"), os.path.join(on_drive, "node_modules"))
        self.refused("uses its packages")
        r = subprocess.run(["bash", TOOL, "park", self.wt], capture_output=True, text=True,
                           env=dict(os.environ, PARK_EXTERNAL=ext))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertFalse(self.has("src/app.ts"))

    def test_the_shared_exclude_file_keeps_its_last_line(self):
        with open(os.path.join(self.main, ".git/info/exclude"), "a") as f:
            f.write("mysecret")
        self.put(self.main, "mysecret", "x")
        self.park()
        self.assertEqual(self.git("status", "--porcelain", cwd=self.main), "")


if __name__ == "__main__":
    unittest.main()
