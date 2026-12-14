"""The rerun hint: after a failed vitest run, ONE advisory stderr line naming the command that reruns only
the failing test files (rd_run.vitest_failures / rerun_hint).

Why: on 2026-12-13 failing runs over 10 min were a third of all pool time - agents reran whole 1-3 h suites
to check one fix. The line is advisory only: it never changes the exit code, the result line or what runs,
and it is left out whenever rrun cannot be sure the suggested command runs exactly the failing files.
"""
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
import test_run  # noqa: E402

rd_run = rdmods.owner("rrun")

SUMMARY = "\n Test Files  %d failed | 7 passed (%d)\n      Tests  %d failed | 40 passed (44)\n"


def vitest_out(paths, n=None):
    """vitest's default-reporter output for failing `paths`: per-test FAIL lines (one file can fail
    several tests; a suite that failed to load shows `[ path ]`), then its summary."""
    lines = [" ❯ %s (3 tests | 1 failed) 20ms" % p for p in paths] + ["", " Failed Tests %d" % len(paths), ""]
    for p in paths:
        lines += ["\x1b[41m FAIL \x1b[49m %s > suite > does a thing" % p, "AssertionError: expected 1 to be 2",
                  " FAIL  %s > suite > does another" % p]
    n = len(paths) if n is None else n
    return "\n".join(lines) + SUMMARY % (n, n + 7, n)


def runs(*outs):
    """The per-run records rrun keeps (one per shard) from each run's whole output."""
    return [rd_run.vitest_failures(o) for o in outs]


class Parse(unittest.TestCase):
    def test_fail_lines_and_summary(self):
        out = vitest_out(["src/a.db.test.ts", "src/b.test.ts"]) + " FAIL  src/c.test.ts [ src/c.test.ts ]\n"
        files, n = rd_run.vitest_failures(out)
        self.assertEqual(files, ["src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])   # deduplicated, in order
        self.assertEqual(n, 2)

    def test_project_tagged_fail_line_makes_it_unsure(self):
        self.assertIsNone(rd_run.vitest_failures(vitest_out(["src/a.test.ts"]) + " FAIL  |unit| src/b.test.ts > x\n"))

    def test_only_a_whole_summary_counts(self):
        self.assertEqual(rd_run.vitest_failures(" Test Files  2 failed (2)\n")[1], 2)          # all failed
        self.assertEqual(rd_run.vitest_failures(" Test Files  1 failed | 2 passed | 1 skipped (4)\n")[1], 1)
        for cut in (" Test Files  3 failed\n", " Test Files  3 failed | 10 passed\n", " Test Files  3 failed (",
                    " Test Files  3 failed | 10 passed (14)\n",                                  # does not add up
                    " Test Files  3 failed | 10 exploded (13)\n", " Test Files  9" * 5 + " failed (1)\n",
                    " Test Files  %s failed | 1 passed (2)\n" % ("9" * 4301)):
            r = rd_run.vitest_failures(cut)                                     # unreadable or not adding up:
            self.assertTrue(r is None or r[1] is None, cut[:60])                # no count, so no hint

    def test_any_line_the_strict_patterns_cannot_read_makes_it_unsure(self):
        whole = vitest_out(["src/a.test.ts"])
        # a later cut-off summary must not leave an earlier whole one standing
        self.assertIsNone(rd_run.vitest_failures(whole + " Test Files  2 failed\n"))
        # a project-tagged FAIL whose path has a space escapes the strict pattern: still unsure
        self.assertIsNone(rd_run.vitest_failures(whole + " FAIL  |unit| src/b file.test.ts > x\n"))
        self.assertIsNone(rd_run.vitest_failures(whole + " FAIL  src/b file.test.ts > x\n"))

    def test_passing_summary_counts_zero_and_no_summary_is_none(self):
        self.assertEqual(rd_run.vitest_failures(" Test Files  9 passed (9)\n"), ([], 0))
        self.assertEqual(rd_run.vitest_failures(" FAIL  src/a.test.ts > x\n"), (["src/a.test.ts"], None))
        # jest's summary is not vitest's
        self.assertEqual(rd_run.vitest_failures("FAIL src/a.test.ts\nTest Suites: 1 failed, 1 total\n"),
                         (["src/a.test.ts"], None))


class Hint(unittest.TestCase):
    def setUp(self):
        self.top = tempfile.mkdtemp(prefix="hint-", dir=rdmods.TEST_HOME)
        self.write_pkg(self.top, {"test": "vitest run", "test:db": "node scripts/test-with-db.mjs",
                                  "test:all": "vitest run && tsc --noEmit", "lint": "eslint ."})

    @staticmethod
    def write_pkg(d, scripts):
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "package.json"), "w") as f:
            json.dump({"scripts": scripts}, f)

    def hint(self, argv, rc=1, recs=None, cwd=None, expect=1):
        recs = runs(vitest_out(["src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])) if recs is None else recs
        return rd_run.rerun_hint(argv, rc, recs, cwd or self.top, self.top, expect)

    def cmd_of(self, line):
        self.assertIsNotNone(line)
        self.assertTrue(line.startswith("rrun: next: rerun only the "), line)
        self.assertTrue(line.endswith(" (then the full suite once when they pass)"), line)
        return shlex.split(line.split(" failing files: ", 1)[1].rsplit(" (then", 1)[0])

    def test_plain_vitest_failure(self):
        line = self.hint(["npx", "vitest", "run"])
        self.assertEqual(line, "rrun: next: rerun only the 3 failing files: rrun npx vitest run src/a.db.test.ts "
                               "src/b.test.ts src/c.test.ts (then the full suite once when they pass)")
        # the run's own file filters are replaced (vitest ORs filters: keeping `src/` would rerun all of it);
        # its flags and their values stay
        self.assertEqual(self.cmd_of(self.hint(["npx", "vitest", "run", "src/", "-t", "x y", "--silent"])),
                         ["rrun", "npx", "vitest", "run", "-t", "x y", "--silent",
                          "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        one = self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(["src/a.test.ts"])))
        self.assertIn("rerun only the 1 failing file: rrun npx vitest run src/a.test.ts (", one)

    def test_npm_run_test_db_passthrough(self):
        self.assertEqual(self.cmd_of(self.hint(["npm", "run", "test:db"])),
                         ["rrun", "npm", "run", "test:db", "--", "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        self.assertEqual(self.cmd_of(self.hint(["--", "npm", "run", "test:db", "--", "src/__tests__/", "--bail", "1"])),
                         ["rrun", "npm", "run", "test:db", "--", "--bail", "1",
                          "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        # a script that is one `vitest run` passes its arguments through too
        self.assertEqual(self.cmd_of(self.hint(["npm", "test"]))[:4], ["rrun", "npm", "test", "--"])
        # a script whose arguments land on something else, or that is no vitest run: nothing
        self.assertIsNone(self.hint(["npm", "run", "test:all"]))
        self.assertIsNone(self.hint(["npm", "run", "lint"]))
        self.assertIsNone(self.hint(["npm", "run", "nope"]))

    def test_a_newline_in_a_shell_script_prints_nothing(self):
        os.makedirs(os.path.join(self.top, "true"), exist_ok=True)
        self.assertIsNone(self.hint(["bash", "-c", "cd\ntrue && vitest run"]))

    def test_cd_server_and_prefix_keep_the_shape(self):
        server = os.path.join(self.top, "server")
        self.write_pkg(server, {"test:db": "node scripts/test-with-db.mjs"})
        # `cd server && rrun ...` (the hook's rewrite): rrun ran in server/, so the line cds there first
        self.assertEqual(self.cmd_of(self.hint(["npm", "run", "test:db"], cwd=server)),
                         ["cd", server, "&&", "rrun", "npm", "run", "test:db", "--",
                          "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        # `rrun bash -c 'cd server && vitest run'`: the files go inside the script, after the same cd
        self.assertEqual(self.cmd_of(self.hint(["bash", "-c", "cd server && npx vitest run --silent"])),
                         ["rrun", "bash", "-c", "cd server && npx vitest run --silent src/a.db.test.ts src/b.test.ts "
                          "src/c.test.ts"])
        # npm --prefix server: npm runs the script in server/, where vitest's paths resolve
        self.assertEqual(self.cmd_of(self.hint(["npm", "--prefix", "server", "run", "test:db"])),
                         ["rrun", "npm", "--prefix", "server", "run", "test:db", "--",
                          "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        # a script that does more after the vitest run, or a cd we cannot follow: nothing
        self.assertIsNone(self.hint(["bash", "-c", "cd server && npm run test:db && echo ok"]))
        self.assertIsNone(self.hint(["bash", "-c", "cd $D && npx vitest run"]))
        # a shell wrapper runs vitest itself or gets nothing (an npm script inside, another program, two cds)
        for argv in (["bash", "-c", "cd server && npm run test:db"], ["sh", "-c", "node x.js vitest run"],
                     ["sh", "-c", "cd server && cd src && vitest run"], ["pnpm", "exec", "sh", "-c", "vitest", "run"],
                     ["pnpm", "exec", "sh", "-c", "vitest run"], ["npx", "-y", "foo", "vitest", "run"]):
            self.assertIsNone(self.hint(argv), argv)
        # a shell comment anywhere in the script: nothing
        self.assertIsNone(self.hint(["bash", "-c", "vitest run #x"]))
        self.assertIsNone(self.hint(["bash", "-c", "cd server && vitest run -t 'a#b'"]))
        self.assertIsNotNone(self.hint(["bash", "-c", "cd server && vitest run"]))
        self.assertIsNone(self.hint(["npm", "--prefix", "nowhere", "run", "test:db"]))

    def test_sharded_command_drops_the_shard(self):
        self.assertEqual(self.cmd_of(self.hint(["npx", "vitest", "run", "--shard=2/4", "--reporter=dot"])),
                         ["rrun", "npx", "vitest", "run", "--reporter=dot",
                          "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        self.assertEqual(self.cmd_of(self.hint(["npm", "run", "test:db", "--", "--shard", "1/3"])),
                         ["rrun", "npm", "run", "test:db", "--", "src/a.db.test.ts", "src/b.test.ts", "src/c.test.ts"])
        # rrun's own shards: every shard's files, once each
        recs = runs(vitest_out(["src/a.test.ts"]), vitest_out([]).replace(" 0 failed |", ""),
                    vitest_out(["src/b.test.ts", "src/a.test.ts"]))
        self.assertEqual(self.cmd_of(self.hint(["npx", "vitest", "run"], recs=recs, expect=3)),
                         ["rrun", "npx", "vitest", "run", "src/a.test.ts", "src/b.test.ts"])
        # a shard that gave no record (lost, ran on this Mac): its failures are unknown - nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=recs[:2], expect=3))

    def test_pass_prints_nothing(self):
        self.assertIsNone(self.hint(["npx", "vitest", "run"], rc=0))

    def test_infra_exit_prints_nothing(self):
        for code in (72, 73, 75, 76, 77, 124, 130, 143, 255):
            self.assertIsNone(self.hint(["npx", "vitest", "run"], rc=code), code)
        self.assertIsNone(self.hint(["npx", "vitest", "run"], rc=rd_run.infra(1, "lost")))   # rrun's class, any code

    def test_over_50_failures_prints_nothing(self):
        many = ["src/t%02d.test.ts" % i for i in range(51)]
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(many))))
        self.assertIsNotNone(self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(many[:50]))))

    def test_no_parsable_fail_lines_prints_nothing(self):
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs("Error: Cannot find module 'x'\n")))
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=[]))
        # a summary that names more failed files than the FAIL lines did: output lost - nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(["src/a.test.ts"], n=2))))
        # no vitest summary at all (truncated, or not vitest): nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(" FAIL  src/a.test.ts > x\n")))
        # a path rrun would not put on a command line as is (`..`, or one vitest would read as a flag)
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(["../x.test.ts"]))))
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(vitest_out(["--config=x.test.ts"]))))
        # a project-tagged FAIL line: its path may belong to another project's root - nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run"],
                                    recs=runs(vitest_out(["src/a.test.ts"]) + " FAIL  |unit| src/a.test.ts > x\n")))
        # an incomplete summary (no total): nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run"], recs=runs(
            vitest_out(["src/a.test.ts"]).replace(" | 7 passed (8)", ""))))

    def test_not_a_vitest_command_prints_nothing(self):
        for argv in (["npx", "jest"], ["npx", "tsc", "--noEmit"], ["pnpm", "test"], ["make", "test"]):
            self.assertIsNone(self.hint(argv), argv)
        # an unknown flag before a bare word: its value or a filter? cannot tell - nothing
        self.assertIsNone(self.hint(["npx", "vitest", "run", "--frobnicate", "x"]))


class Hostile(unittest.TestCase):
    def test_a_parser_error_turns_the_hint_off_never_the_scan(self):
        sess = rd_run.Session({}, [], "0" * 32, rd_run.Timing(False))
        with mock.patch.object(rd_run, "vitest_failures", side_effect=ValueError("boom")):
            sess.scan(b" FAIL  src/a.test.ts > x\nEnvironment variable not found: DATABASE_URL\n")
        self.assertIsNone(sess.vfail)
        self.assertEqual(sess.no_db_n, 1)                  # the rest of the scan still ran
        sess.scan(vitest_out(["src/a.test.ts"]).encode() + b"\n", final=True)
        self.assertIsNone(sess.vfail)                      # off for the rest of the run


class EndToEnd(test_run.RunBase):
    """Through the real session relay (fake ssh): the line follows the result line; the result is unchanged."""

    def fake_vitest(self, body):
        test_run.wfile(os.path.join(self.bin, "vitest"), "#!/bin/sh\n" + body, 0o755)

    def rrun_lines(self, r):
        return [x for x in r.stderr.splitlines() if x.startswith("rrun: ")]

    def test_failed_run_gets_the_hint_after_the_result_line(self):
        out = vitest_out(["src/a.test.ts", "src/b.test.ts"])
        self.fake_vitest("cat <<'EOF'\n%s\nEOF\nexit 1\n" % out)
        r = self.rrun("vitest", "run")
        self.assertEqual(r.returncode, 1, r.stderr)
        lines = self.rrun_lines(r)
        k = next(i for i, x in enumerate(lines) if x.startswith("rrun: fail (exit 1"))
        self.assertEqual(lines[k + 1], "rrun: next: rerun only the 2 failing files: rrun vitest run src/a.test.ts "
                                       "src/b.test.ts (then the full suite once when they pass)")
        self.assertEqual(sum(1 for x in lines if x.startswith("rrun: next: rerun")), 1)

    def test_hostile_output_keeps_the_exit_and_result_line(self):
        self.fake_vitest("echo ' FAIL  src/a.test.ts > x'\nprintf '\\377\\376\\000\\033[99999999999999m junk\\n'\n"
                         "printf ' Test Files  %%s failed | 1 passed (2)\\n' %s\n"
                         "echo ' Test Files  1 failed (1)'\nexit 3\n" % ("9" * 4301))
        p = subprocess.run([test_run.RRUN, "vitest", "run"], cwd=self.wt, env=self.env(), capture_output=True,
                           timeout=60)
        out, err = p.stdout, p.stderr.decode("utf-8", "replace")
        self.assertEqual(p.returncode, 3, err)
        self.assertTrue(any(x.startswith("rrun: fail (exit 3") for x in err.splitlines()), err)
        self.assertIn(b"\xff\xfe\x00", out)                # relayed byte for byte
        self.assertIn(b"9" * 4301, out)
        # a summary line the strict pattern cannot read (the 4301-digit count) makes the hint unsure: none
        self.assertNotIn("rrun: next: rerun", err)

    def test_passing_and_foreign_runs_get_none(self):
        self.fake_vitest("echo ' Test Files  3 passed (3)'\nexit 0\n")
        r = self.rrun("vitest", "run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("rerun only", r.stderr)
        r = self.rrun("/bin/sh", "-c", "printf '%s' \"$0\"; exit 1", vitest_out(["src/a.test.ts"]))
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("rerun only", r.stderr)


if __name__ == "__main__":
    unittest.main()
