"""rd_pool (per-job placement on the worker pool) + rd_run's host loop, failover and flags.

Unit tests drive rd_pool.plan() with canned probe answers; end-to-end tests run the real `rrun`
against a two-worker fleet.json where the fake ssh (tests/test_run.py) gives each worker its own
HOME (FAKE_SSH_HOMES), so each has its own ~/rr, slots and mirrors.
"""
import base64
import fcntl
import gzip
import io
import json
import lzma
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rdmods  # noqa: E402
import test_run  # noqa: E402  (fixture base + fake ssh; its RunTest is not re-collected here)
import test_measure  # noqa: E402  (the contention fixture shared with rd-measure's curve)

import rd_pool  # noqa: E402

rd_common = rdmods.owner("RRUN_STATE")
rd_run = rdmods.owner("rrun")


def hashlib_sha256_files(top, names):
    """rr_runner.pl sha_files() written out: name + NUL, then the file's bytes."""
    import hashlib
    h = hashlib.sha256()
    for n in names:
        h.update(n.encode() + b"\0")
        with open(os.path.join(top, n), "rb") as f:
            h.update(f.read())
    return h.hexdigest()


def worker(name, speed=1.0, max_slots=2, heavy_slots=1, enabled=True, mem_gb=16):
    return {"name": name, "alias": name, "ip": "100.64.0.%d" % (len(name) + ord(name[-1]) % 50),
            "port": 22, "user": "rd", "os": "linux", "roles": ["worker"], "speed": speed,
            "max_slots": max_slots, "heavy_slots": heavy_slots, "mem_gb": mem_gb, "enabled": enabled}


def write_fleet(path, machines):
    with open(path, "w") as f:
        json.dump({"version": 1, "client_keys": [], "machines": machines}, f)


def probe(slots_cap=2, slots_busy=0, heavy_cap=1, heavy_busy=0, mem_mb=16000, load=0.0, ncpu=4,
          warm_git=1, warm_deps=1, speed=None, share="max", mem_free_pct=60, warm_wt=None):
    p = {"slots_cap": slots_cap, "slots_busy": slots_busy, "heavy_cap": heavy_cap,
         "heavy_busy": heavy_busy, "mem_avail_mb": mem_mb, "load1": load, "ncpu": ncpu, "mem_free_pct": mem_free_pct,
         "warm_git": warm_git, "warm_deps": warm_deps, "share": share}
    if speed is not None:
        p["speed"] = speed
    if warm_wt is not None:          # None: a probe that was not asked for a worktree id
        p["warm_wt"] = warm_wt
    return p


class Classify(unittest.TestCase):
    def test_a_shell_script_that_runs_test_db_is_a_db_job(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "checks.sh"), "w") as f:
            f.write("set -e\nnpx tsc --noEmit\n(cd server && npm run test:db -- src/x.db.test.ts)\n")
        with open(os.path.join(d, "unit.sh"), "w") as f:
            f.write("npx vitest run src/a.test.ts\n")
        self.assertTrue(rd_pool.classify(["bash", "checks.sh"], cwd=d)["db"])
        self.assertFalse(rd_pool.classify(["bash", "unit.sh"], cwd=d)["db"])
        self.assertFalse(rd_pool.classify(["bash", "missing.sh"], cwd=d)["db"])

    def test_a_job_that_runs_docker_itself_goes_to_a_worker_with_docker(self):
        """2026-12-25: a dev push stopped because its smoke script (`docker ps`, then throwaway Postgres
        containers) was classed normal and placed on airm2, which has no Docker. Only the db class is placed
        on a Docker worker. A script that only mentions docker (a comment, a message) stays as it was."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "smoke.sh"), "w") as f:
            f.write("set -e\nif ! docker ps >/dev/null 2>&1; then\n  echo 'INFRA: docker daemon not reachable' >&2\n"
                    "  exit 3\nfi\nnode 01-smoke.mjs\n")
        with open(os.path.join(d, "talks.sh"), "w") as f:
            f.write("# connects through `docker exec psql` on the CI host\n"
                    "echo 'docker daemon not reachable is an infra result'\nnpx vitest run src/a.test.ts\n")
        self.assertEqual(rd_pool.classify(["bash", "smoke.sh"], cwd=d)["cls"], "db")
        self.assertFalse(rd_pool.classify(["bash", "talks.sh"], cwd=d)["db"])
        for cmd in ("docker ps && npm test", "set -e; docker compose up -d db; npx vitest run",
                    "(docker run --rm postgres:17-alpine true)"):
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", cmd])["cls"], "db")
        for cmd in ("echo docker daemon not reachable", "npm run check:docker-files", "cat docs/docker.md"):
            with self.subTest(cmd=cmd):
                self.assertFalse(rd_pool.classify(["bash", "-c", cmd])["db"])

    def test_scripts_a_command_names_or_carries_are_read_for_docker_and_browsers(self):
        """12-27: `node 04-health.mjs` (docker two imports down) went to airm2, a base64 browser script to trialvm."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        os.mkdir(os.path.join(d, "a"))
        for name, text in (("a/health.mjs", "import { startPg } from './_pg.mjs';\n"),
                           ("a/_pg.mjs", "import { probe } from '../smoke.mjs';\nimport './health.mjs';\n"),
                           ("smoke.mjs", "execFileSync('docker', args);\n"),
                           ("talks.mjs", "// execFileSync('docker', args)\nconsole.log('docker, please');\n")):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        self.assertEqual(rd_pool.classify(["bash", "-c", "OK=1 node a/health.mjs"], cwd=d)["cls"], "db")
        self.assertFalse(rd_pool.classify(["node", "talks.mjs"], cwd=d)["db"])
        walk = ("import { chromium } from 'playwright';\n" + "await page.click('x');\n" * 9).encode()
        for raw in (walk, gzip.compress(walk + os.urandom(150).hex().encode())):
            blob = base64.b64encode(raw).decode()
            job = rd_pool.classify(["bash", "-c", "W=%s; echo $W | base64 -d > w.mjs; node w.mjs" % blob], cwd=d)
            self.assertEqual(job["cls"], "browser")
            job = rd_pool.classify(["bash", "-c", "W=%s; npm run test:db && npx tsc --noEmit; node w.mjs" % blob], cwd=d)
            self.assertEqual((job["cls"], job["need_gb"], job.get("opens_browser")), ("db", 8, True))
        self.assertEqual(rd_pool.classify(["bash", "-c", "echo " + base64.b64encode(os.urandom(300)).decode()])["cls"], "normal")

    def test_a_browser_script_packed_inside_a_packed_script_is_a_browser_job(self):
        pack = lambda text: base64.b64encode(gzip.compress(text)).decode()                    # noqa: E731
        walk = b"import { chromium } from 'playwright';\n// " + os.urandom(150).hex().encode()
        shell = b"echo %s | base64 -d | gunzip > w.mjs; node w.mjs\n" % pack(walk).encode()
        got = rd_pool.classify(["bash", "-c", "echo %s | base64 -d | gunzip | bash" % pack(shell)])
        self.assertEqual(got["cls"], "browser")

    def test_a_packed_shell_script_that_calls_docker_needs_a_worker_with_docker(self):
        """12-30: a packed walk (`docker ps || exit 9`, then a browser) counted as a job without Docker."""
        pad = "# %s\n" % os.urandom(150).hex()
        walk = "import { chromium } from 'playwright';\n"
        for script, db in (("docker ps >/dev/null || exit 9\nnode w.mjs\n", True),
                           ("# docker ps\nnode w.mjs\n", False),
                           ("// docker run is not used here\n", False)):
            blob = base64.b64encode(gzip.compress((script + walk + pad).encode())).decode()
            job = rd_pool.classify(["bash", "-c", "echo %s | base64 -d | gunzip | bash" % blob])
            self.assertEqual((job["db"], job["cls"]), (db, "browser"), script)

    def test_a_docker_and_browser_job_with_only_a_small_type_check_stays_a_browser_job(self):
        """12-30: one-job.sh (throwaway Postgres, type-check of its own test files, playwright) counted as an 8 GB db
        job, lost the browser place and ran on win1, which has no browser."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        for check, cls in (("npx tsc -p ../server/scripts/team-areas-e2e/cases/tsconfig.json", "browser"),
                           ("npx tsc --noEmit", "db")):
            with open(os.path.join(d, "one.sh"), "w") as f:
                f.write("docker ps >/dev/null || exit 3\n%s || exit 4\nnpx playwright test --workers=1\n" % check)
            job = rd_pool.classify(["bash", "-c", "PORT=1 bash one.sh; echo done"], cwd=d)
            self.assertEqual((job["cls"], job["db"]), (cls, True), check)

    def test_a_script_named_as_an_argument_of_the_script_beside_it_is_read_too(self):
        """12-30: `run.sh hub-recover.mjs` starts `node walks/$1`, a browser; it went to win1, which has none."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        os.mkdir(os.path.join(d, "walks"))
        for name, text in (("walks/run.sh", 'docker info || exit 75\nnode walks/"$1"\n'),
                           ("walks/recover.mjs", "import { open } from './open.mjs';\n"),
                           ("walks/open.mjs", "export const { chromium } = createRequire(p)('@playwright/test');\n"),
                           ("walks/list.mjs", "console.log(1);\n")):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        for name, cls in (("recover.mjs", "browser"), ("list.mjs", "normal"), ("missing.mjs", "normal")):
            self.assertEqual(rd_pool.classify(["bash", "-c", "bash walks/run.sh " + name], cwd=d)["cls"],
                             "db" if cls == "normal" else cls, name)

    def test_job_classes(self):
        table = [
            (["npm", "run", "test:db"], "db", False, False, True),
            (["npm", "run", "test:db:migrated", "--", "--testTimeout=1"], "db", False, False, True),   # 2026-11-11
            (["npm", "--prefix", "server", "run", "test:db:rls"], "db", False, False, True),
            (["sh", "-c", "cd server && npm run test:db:x.y-z"], "db", False, False, True),
            (["npm", "run", "test:dbx"], "normal", False, False, False),
            (["node", "scripts/test-with-db.mjs", "a.ts"], "db", False, False, True),
            (["npx", "tsc", "--noEmit", "-p", "tsconfig.json"], "heavy", True, False, True),
            (["npm", "run", "check:server-test-typecheck"], "heavy", True, False, True),
            (["npm", "run", "typecheck"], "heavy", True, False, True),
            (["node", "--max-old-space-size=6144", "x.mjs"], "heavy", False, False, True),
            (["npm", "run", "lint"], "light", True, True, False),
            (["npx", "eslint", "."], "light", True, True, False),
            (["npm", "run", "check:enqueue-trace"], "light", False, False, True),   # 4 GB: never on an agent's Mac
            (["npm", "run", "check:brand"], "light", False, True, False),
            (["npx", "vitest", "run"], "normal", True, False, False),
            (["npm", "run", "test:unit"], "normal", False, False, False),
            (["/bin/sh", "-c", "true"], "normal", False, False, False),
        ]
        for argv, cls, retry, local, never in table:
            with self.subTest(argv=argv):
                j = rd_pool.classify(argv)
                self.assertEqual((j["cls"], j["retry_ok"], j["local_ok"], j["never_local"]),
                                 (cls, retry, local, never))
        b = rd_pool.classify(["npm", "run", "build"], ["server/dist"])
        self.assertEqual((b["cls"], b["retry_ok"], b["local_ok"]), ("build", True, False))
        self.assertEqual(rd_pool.classify(["npx", "tsc", "--noEmit"])["need_gb"], 6)

    def test_a_check_or_lint_that_also_runs_tests_is_no_small_job(self):
        for cmd in ("npm run -s check:mobile-coverage\nnpx vitest run", "npx eslint . && npx vitest run src/a.test.ts",
                    "npm run check:brand; npm --prefix server run test:unit", "npm run lint && npm test",
                    "npm run check:brand && npx jest", "npm run check:brand && yarn test"):
            with self.subTest(cmd=cmd):
                j = rd_pool.classify(["bash", "-c", cmd])
                self.assertEqual((j["cls"], j["need_gb"], j["local_ok"]), ("normal", 2, False))
        for cmd in ("npm run check:test-names", "npx eslint tests/ && npm run check:brand"):
            with self.subTest(cmd=cmd):
                self.assertTrue(rd_pool.classify(["bash", "-c", cmd])["local_ok"])

    def test_big_checks_plan_their_measured_memory_and_never_run_on_an_agents_mac(self):
        for cmd in ("npm run check:tenant-context-coverage",
                    "npm run -s check:treatment-spine && npm run -s check:tenant-context-coverage",
                    "npm run check:trusted-infra-callers; echo $?", "node scripts/check-enqueue-trace.mjs>out.log",
                    "node scripts/check-tenant-context-coverage.mjs",
                    "node server/scripts/route-matrix-extract.mjs", "npm run check:db-all"):
            with self.subTest(cmd=cmd):
                j = rd_pool.classify(["bash", "-c", cmd])
                self.assertEqual((j["need_gb"], j["local_ok"], j["never_local"]), (5, False, True))
        for cmd in ("npm run check:tenant-context-coverage:self-test",
                    "node scripts/check-tenant-context-coverage.mjs --self-test", "npm run check:tab-citation-coverage"):
            with self.subTest(cmd=cmd):
                self.assertLess(rd_pool.classify(["bash", "-c", cmd])["need_gb"], 5)
        self.assertEqual(rd_pool.classify(["npm", "run", "typecheck"])["need_gb"], 6)      # a larger need stays

    def test_a_heap_flag_inside_a_package_script_counts(self):
        d = os.path.join(rdmods.TEST_HOME, "bigheap")
        for sub, scripts in (("", {"check:x": "node --max-old-space-size=4096 x.mjs", "check:y": "node y.mjs",
                                   "check:x:self-test": "node --max-old-space-size=4096 x.mjs --self-test",
                                   "demo:all": "node a.mjs && node scripts/gen-demo-endpoints.mjs --check && vite"}),
                             ("server", {"check:z": "NODE_OPTIONS=--max-old-space-size=8192 node z.mjs"})):
            os.makedirs(os.path.join(d, sub), exist_ok=True)
            with open(os.path.join(d, sub, "package.json"), "w") as f:
                json.dump({"scripts": scripts}, f)
        for argv, need in ((["npm", "run", "-s", "check:x"], 5), (["npm", "run", "check:y"], 1),
                           (["bash", "-c", "npm run check:y && npm run check:x"], 5),
                           (["bash", "-c", "cd server && npm run check:z"], 5),
                           (["npm", "--prefix", "server", "run", "check:z"], 5),
                           (["npm", "run", "check:x:self-test"], 1),
                           (["npm", "run", "check:missing"], 1)):
            with self.subTest(argv=argv):
                j = rd_pool.classify(argv, cwd=d)
                self.assertEqual((j["need_gb"], j["local_ok"]), (need, need == 1))
        self.assertEqual(rd_pool.classify(["npm", "run", "demo:all"], cwd=d)["need_gb"], 5)  # a big check inside it
        self.assertTrue(rd_pool.classify(["npm", "run", "check:x"])["local_ok"])           # no cwd: argv only

    def test_the_server_test_typecheck_never_lands_on_an_8gb_worker_however_it_is_called(self):
        small = rd_pool.Host("airm2", {"host": "airm2"}, {"mem_gb": 8, "classes": ["light", "normal", "heavy"]})
        for cmd in ("node scripts/check-server-test-typecheck.mjs", "npm run check:server-test-typecheck",
                    "npm run -s check:server-test-typecheck; echo $?",
                    "(node ../scripts/check-server-test-typecheck.mjs)",
                    "node scripts/check-server-test-typecheck.mjs>out.log",
                    "python3 - <<'E'\nsp.run(['npm','run','check:server-test-typecheck'])\nE",
                    'node -e \'spawnSync("npm",["run","check:server-test-typecheck"])\''):
            with self.subTest(cmd=cmd):
                j = rd_pool.classify(["bash", "-c", cmd])
                self.assertEqual((j["cls"], j["need_gb"], j["never_local"]), ("heavy", 11, True))
                self.assertIsNotNone(rd_pool.eligibility(small, j))

    def test_a_packed_or_filed_script_is_sized_like_the_same_words_in_the_command(self):
        """win1 (11 GB) took two 12 GB server type checks as 2 GB "normal" jobs: the command carried them as base64."""
        d = os.path.join(rdmods.TEST_HOME, "packed")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "package.json"), "w") as f:
            json.dump({"scripts": {"check:x": "node --max-old-space-size=4096 x.mjs"}}, f)
        pad = "echo %s\n" % " ".join(str(n * n) for n in range(60))         # long enough when packed, too
        for body, cls, need in (("export NODE_OPTIONS=--max-old-space-size=12288\n"
                                 "node scripts/check-server-test-typecheck.mjs\n", "heavy", 11),
                                ("npx tsc -p server/tsconfig.json --noEmit\n", "heavy", 6),
                                ("node scripts/run-guard-tier.mjs needs-install\n", "heavy", 8),
                                ("node scripts/check-tenant-context-coverage.mjs\n", "normal", 5),
                                ("npm run check:x\n", "normal", 5),
                                ("cd server; npm run test:db -- a.db.test.ts\n", "db", 2),
                                ("npx tsc --noEmit; cd server; npm run test:db -- a.db.test.ts\n", "db", 8),
                                ("# tsc and check:server-test-typecheck ran before\necho ok\n", "normal", 2)):
            text = (pad + body).encode()
            with open(os.path.join(d, "x.sh"), "wb") as f:
                f.write(text)
            b64 = lambda raw: base64.b64encode(raw).decode()                              # noqa: E731
            for how, cmd in (("plain", "echo %s | base64 -d > /tmp/a.sh; bash /tmp/a.sh" % b64(text)),
                             ("gzip", "echo %s | base64 -d | gunzip | bash" % b64(gzip.compress(text))),
                             ("xz", "echo '%s' | base64 -d | xz -d | bash" % b64(lzma.compress(text))),
                             ("file", "bash x.sh")):
                with self.subTest(body=body, how=how):
                    j = rd_pool.classify(["bash", "-c", cmd], cwd=d)
                    self.assertEqual((j["cls"], j["need_gb"]), (cls, need))
                    self.assertFalse(j["local_ok"])

    def test_a_separator_right_after_the_name_does_not_hide_a_db_job_or_a_typecheck(self):
        for cmd, cls in ((": test:db; bash x.sh", "db"), ("(npm run test:db)", "db"),
                         ("npm run test:db:rls&& echo ok", "db"), ("node scripts/test-with-db.mjs|tail -3", "db"),
                         ("npm run typecheck; echo $?", "heavy"), ("(cd server && npx tsc)", "heavy"),
                         ("npm run test:dbx; true", "normal")):
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", cmd])["cls"], cls)

    def test_browser_work_is_recognised_in_the_command_and_in_the_script_it_runs(self):
        d = os.path.join(rdmods.TEST_HOME, "browserjobs")
        for name, text in (("walk.sh", "cd client\nnpx playwright test -c x.config.ts\n"),
                           ("shot.mjs", "import { webkit } from 'playwright'\n"),
                           ("img.sh", "docker run --rm mcr.microsoft.com/playwright:v1.61.0-noble true\n"),
                           ("plain.sh", "# playwright runs elsewhere\necho ok\n"), ("plain.mjs", "console.log(1)\n"),
                           ("client/package.json", json.dumps({"scripts": {
                               "e2e:mobile": "FULL=1 playwright test -c m.ts", "typecheck:e2e": "tsc -p tsconfig.e2e.json"}}))):
            os.makedirs(os.path.dirname(os.path.join(d, name)), exist_ok=True)
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        for cmd in ("npx playwright test --config playwright.mobile.config.ts e2e/mobile",
                    "cd client && MOBILE_E2E_PORT=4711 npx playwright test -c playwright.mobile.config.ts; echo $?",
                    "cd client && npx playwright install webkit", "docker run --rm mcr.microsoft.com/playwright:v1 true",
                    "bash walk.sh phone owner 1", "node shot.mjs", "bash img.sh", "cd client && npm run e2e:mobile",
                    "npm --prefix client run e2e:mobile", "npm run test:db; npx playwright test",
                    """node -e "require('playwright').chromium.launch()" """, 'node -e "require(\\"playwright\\")"'):
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", cmd], cwd=d)["cls"], "browser")
        self.assertEqual(rd_pool.classify(["bash", "walk.sh"], cwd=d)["cls"], "browser")
        self.assertEqual(rd_pool.classify(["node", "shot.mjs"], cwd=d)["cls"], "browser")
        for cmd, cls in (("bash plain.sh", "normal"), ("node plain.mjs", "normal"),
                         ("cd client && npm run typecheck:e2e", "heavy"), ("npx vitest run src/lib/playwright.test.ts", "normal"),
                         ("npm run check:server-test-typecheck && npx playwright test", "heavy")):   # 10 GB: not on the laptop
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", cmd], cwd=d)["cls"], cls)

    def test_a_script_that_only_searches_for_or_prints_the_browser_command_is_no_browser_job(self):
        d = os.path.join(rdmods.TEST_HOME, "browserwords")
        os.makedirs(d, exist_ok=True)
        for name, text, cls in (
                ("check.mjs", "if (!text.includes('FULL=1 playwright test -c m.ts')) process.exit(1)\n", "normal"),
                ("hint.mjs", "console.log('run: npx playwright test');\n", "normal"),
                ("selftest.mjs", """const f = {'p.json': '{"scripts":{"e2e":"FULL=1 playwright test -c m.ts"}}\\n'}\n""", "normal"),
                ("run.mjs", "console.log('starting'); execSync('npx playwright test')\n", "browser"),
                ("both.mjs", "console.log('npx playwright test'); execSync('npx playwright test')\n", "browser"),
                ("later.mjs", "const cmd = 'npx playwright test'; execSync(cmd)\n", "browser"),
                ("inside.mjs", "console.log(`${execSync('npx playwright test')}`)\n", "browser")):
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
            with self.subTest(name=name):
                self.assertEqual(rd_pool.classify(["node", name], cwd=d)["cls"], cls)

    def test_a_browser_job_goes_only_to_a_worker_that_lists_the_class(self):
        job = rd_pool.classify(["npx", "playwright", "test"])
        self.assertFalse(job["retry_ok"] or job["local_ok"])
        self.assertTrue(job["never_local"])
        laptop = rd_pool.Host("laptop", {"host": "laptop"}, {"mem_gb": 8.5, "classes": ["browser"]})
        anything = rd_pool.Host("hp", {"host": "hp"}, {"mem_gb": 32})
        self.assertIsNone(rd_pool.eligibility(laptop, job))
        self.assertIn("browser", rd_pool.eligibility(anything, job))
        self.assertIsNotNone(rd_pool.eligibility(laptop, rd_pool.classify(["npx", "vitest", "run"])))

    def test_a_job_that_may_open_webkit_stays_off_a_machine_whose_webkit_cannot_start(self):
        d = os.path.join(rdmods.TEST_HOME, "webkitjobs")
        os.makedirs(d, exist_ok=True)
        files = {"package.json": json.dumps({"scripts": {"e2e:phone": "playwright test -c phone.config.ts"}}),
                 "playwright.config.ts": "projects: [{ name: 'chromium', use: devices['Desktop Chrome'] }]",
                 "phone.config.ts": "// phones\nprojects: [{ name: 'phone', use: devices['iPhone 14'] }, { name: 'phone-chromium' }]",
                 "walk.sh": "npx playwright test -c phone.config.ts\n",
                 "shot.mjs": "import { chromium } from 'playwright';\n",
                 "safari.mjs": "import { webkit } from 'playwright';\n"}
        for name, text in files.items():
            with open(os.path.join(d, name), "w") as f:
                f.write(text)
        mac = rd_pool.Host("mac", {"host": "mac"}, {"mem_gb": 64, "classes": ["browser"], "no_webkit": True})
        laptop = rd_pool.Host("laptop", {"host": "laptop"}, {"mem_gb": 8.5, "classes": ["browser"]})

        def why(host, cmd):
            return rd_pool.eligibility(host, rd_pool.classify(["bash", "-c", cmd], cwd=d))
        for cmd in ("npx playwright test -c phone.config.ts", "npx playwright test --config=phone.config.ts",
                    "npm run e2e:phone", "bash walk.sh", "node safari.mjs", "npx playwright test --project=webkit",
                    "npx playwright test -c phone.config.ts --project=phone",
                    "npx playwright test && npx playwright test -c phone.config.ts"):
            with self.subTest(cmd=cmd):
                self.assertIn("WebKit", why(mac, cmd) or "")
                self.assertIsNone(why(laptop, cmd))
        for cmd in ("npx playwright test", "node shot.mjs", "npx playwright test -c phone.config.ts --project=phone-chromium",
                    "npm run e2e:phone -- --project phone-chromium"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(why(mac, cmd))

    def test_the_browser_tests_own_type_check_adds_no_memory_to_a_browser_job(self):
        pw = "npx playwright test -c desktop.config.ts"
        for cmd, need in (("npm run typecheck:e2e; " + pw, 3), ("cd client; npm run typecheck:e2e; t=$?; " + pw, 3),
                          ("npm run typecheck; " + pw, 6), ("npm run typecheck:e2e && npx tsc --noEmit; " + pw, 6),
                          ("NODE_OPTIONS=--max-old-space-size=8192 npm run typecheck:e2e; " + pw, 6)):
            with self.subTest(cmd=cmd):
                job = rd_pool.classify(["bash", "-c", cmd])
                self.assertEqual((job["cls"], job["need_gb"]), ("browser", need))

    def test_a_project_whose_name_hides_its_engine_is_read_from_the_config(self):
        """12-27: mobile-narrow is a Pixel; its runs waited hours for the one machine with WebKit."""
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d)
        with open(os.path.join(d, "m.config.ts"), "w") as f:
            f.write("projects: [\n { name: 'mobile-webkit', use: { ...devices['iPhone 14'] } },\n"
                    " {\n  name: 'narrow',\n  use: { ...devices['Pixel 7'] } },\n { name: 'tablet', use: { ...devices['iPad Mini'] } }]")
        with open(os.path.join(d, "odd.config.ts"), "w") as f:
            f.write("projects: [{ use: { ...devices['iPhone 14'] }, name: 'narrow' }]")
        for cmd, webkit in (("-c m.config.ts --project=mobile-chromium --project=narrow", False),
                            ("-c m.config.ts --project narrow", False), ("-c m.config.ts --project=tablet", True),
                            ("-c m.config.ts --project=narrow --project=mobile-webkit", True),
                            ("-c m.config.ts --project=unknown", True), ("-c odd.config.ts --project=narrow", True)):
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", "npx playwright test " + cmd], cwd=d)["webkit"], webkit)

    def test_a_mac_never_gets_a_job_its_memory_floor_would_always_refuse(self):
        """12-27: an 11 GB check that could only go to a 16 GB Mac was refused there every 30 s for 12 h."""
        job = rd_pool.classify(["npm", "run", "check:server-test-typecheck"])
        for os_, gb, fits in (("darwin", 16, False), ("darwin", 64, True), ("linux", 16, True)):
            host = rd_pool.Host("w", {"host": "w"}, {"classes": ["heavy", "normal"]})
            host.probe = {"os": os_, "mem_total_mb": gb * 1024}
            with self.subTest(os=os_, gb=gb):
                self.assertEqual(rd_pool.eligibility(host, job) is None, fits)
                self.assertIsNone(rd_pool.eligibility(host, dict(job, need_gb=8)))

    def test_a_browser_job_is_mixed_only_when_it_names_webkit_and_another_engine(self):
        d = os.path.join(rdmods.TEST_HOME, "mixedjobs")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "phone.config.ts"), "w") as f:
            f.write("projects: [{ name: 'phone', use: devices['iPhone 14'] }, { name: 'phone-chromium' }]")
        with open(os.path.join(d, "safari.mjs"), "w") as f:
            f.write("import { webkit } from 'playwright';\n")
        for cmd, mixed in (("npx playwright test -c phone.config.ts", True),
                           ("npx playwright test --project=webkit --project=chromium", True),
                           ("npx playwright test -c phone.config.ts --project=phone", False),
                           ("npx playwright test --project=webkit", False),
                           ("npx playwright test --project=chromium", False), ("node safari.mjs", False)):
            with self.subTest(cmd=cmd):
                self.assertEqual(rd_pool.classify(["bash", "-c", cmd], cwd=d)["webkit_mixed"], mixed)

    def test_the_browser_machine_takes_one_short_small_job_only_while_nobody_browses(self):
        entry = {"mem_gb": 8.5, "heavy_slots": 0, "classes": ["browser", "light", "normal"], "browser_first": True}
        unit, page = rd_pool.classify(["npx", "vitest", "run"]), rd_pool.classify(["npx", "playwright", "test"])
        quiet = {"slots_busy": 0, "waiting": 0, "browsers_open": 0, "warm_deps": 1}

        def why(job, cost_s=60, **seen):
            laptop = rd_pool.Host("laptop", {"host": "laptop"}, entry)
            laptop.probe = dict(quiet, **seen)
            return rd_pool.eligibility(laptop, job, cost_s, probed=True)
        self.assertIsNone(why(unit))
        for seen in ({"slots_busy": 1}, {"waiting": 1}, {"browsers_open": 1}):
            with self.subTest(seen=seen):
                self.assertIn("browser", why(unit, **seen))
                self.assertIsNone(why(page, **seen))
        self.assertIn("long", why(unit, cost_s=3600))
        self.assertIsNone(why(page, cost_s=3600))
        self.assertIsNotNone(why(dict(unit, priority=True)))
        self.assertIsNotNone(why(rd_pool.classify(["npx", "tsc", "--noEmit"])))

    def test_db_job_that_typechecks_needs_8gb_and_skips_small_workers(self):
        """A guard tier (or a db command with tsc in it) holds a DB and a full tsc at once: 8 GB, so the
        8-8.5 GB workers never get it (2026-11-21: one swapped the laptop for 90 min). Plain db / tsc keep theirs."""
        guard = rd_pool.classify(["sh", "-c", "node scripts/run-guard-tier.mjs needs-install"])
        both = rd_pool.classify(["sh", "-c", "npx tsc --noEmit && npm run test:db"])
        plain = rd_pool.classify(["npm", "run", "test:db"])
        self.assertEqual((guard["cls"], guard["db"], guard["need_gb"]), ("heavy", False, 8))   # no DB in a tier
        self.assertEqual(both["need_gb"], 8)
        self.assertEqual(plain["need_gb"], 2)
        j = rd_pool.classify(["sh", "-c", "npm run test:db && npx tsc; true"])
        self.assertEqual((j["cls"], j["need_gb"]), ("db", 8))              # ; never slips past
        j = rd_pool.classify(["sh", "-c", """node "./scripts/run-guard-tier.mjs" needs-install"""])
        self.assertEqual((j["cls"], j["need_gb"]), ("heavy", 8))           # quotes never slip past
        j = rd_pool.classify(["sh", "-c", "node scripts/run-guard-tier.mjs no-install && npm run test:db"])
        self.assertEqual((j["cls"], j["need_gb"]), ("db", 8))              # a tier chained with a DB job stays db
        small = rd_pool.Host("laptop", {"host": "laptop"},
                             {"mem_gb": 8.5, "classes": ["light", "normal", "db", "heavy"]})
        big = rd_pool.Host("hp", {"host": "hp"}, {"mem_gb": 24})
        self.assertEqual(rd_pool.eligibility(small, guard), "needs about 8 GB; it has 8.5 GB")
        self.assertIsNone(rd_pool.eligibility(big, guard))
        self.assertIsNone(rd_pool.eligibility(small, plain))
        self.assertIsNone(rd_pool.eligibility(small, rd_pool.classify(["npx", "tsc", "--noEmit"])))

    def test_eligibility_judges_memory_on_the_probes_live_total_over_fleet_mem_gb(self):
        """2026-11-25: a probed worker's live total RAM (probe mem_total_mb) decides "needs about N GB", so a
        RAM upgrade counts before anyone edits fleet.json; fleet mem_gb is the fallback for an unprobed plan."""
        guard = rd_pool.classify(["sh", "-c", "node scripts/run-guard-tier.mjs needs-install"])    # 8 GB
        up = rd_pool.Host("laptop", {"host": "laptop"}, {"mem_gb": 8.5, "heavy_slots": 1})
        up.probe = {"mem_total_mb": 16384, "heavy_cap": 1}                     # upgraded: the probe sees 16 GB
        self.assertIsNone(rd_pool.eligibility(up, guard))
        down = rd_pool.Host("hp", {"host": "hp"}, {"mem_gb": 32, "heavy_slots": 6})
        down.probe = {"mem_total_mb": 7800, "heavy_cap": 0, "heavy_ram_cap": 0}  # the fleet says more than it has
        self.assertEqual(rd_pool.eligibility(down, guard), "needs about 8 GB; it has 7.6 GB")
        self.assertAlmostEqual(rd_pool.mem_total_gb(down), 7800 / 1024.0)     # unrounded: only messages round
        edge = rd_pool.Host("e", {"host": "e"}, {"mem_gb": 32})
        edge.probe = {"mem_total_mb": 9 * 1024 - 20}                         # 8.98 GB: under 8 + 1, though "9.0"
        self.assertEqual(rd_pool.eligibility(edge, guard), "needs about 8 GB; it has 9 GB")
        down.probe = None                                                      # unprobed: the fleet value
        self.assertIsNone(rd_pool.eligibility(down, guard))
        self.assertEqual(rd_pool.mem_total_gb(down), 32)
        # its RAM holds no heavy job (ram_heavy_cap 0) though the fleet allows some: said so, not the share level
        tiny = rd_pool.Host("t", {"host": "t"}, {"mem_gb": 8, "heavy_slots": 1})
        tiny.probe = {"mem_total_mb": 11264, "heavy_cap": 0, "heavy_ram_cap": 0}
        self.assertEqual(rd_pool.eligibility(tiny, rd_pool.classify(["npx", "tsc", "--noEmit"])),
                         "has no heavy-job slot (its 11 GB of RAM holds none: rr_runner.pl ram_heavy_cap)")

    def test_check_ui_names_are_check_scripts(self):
        """rr_route_patterns (the hook / npm shim): `check:ui-*` is a check; a bare `:ui` segment
        (`check:ui`, `check:ui:fast`) is an interactive UI run and stays here."""
        import re
        pats = rd_common.DEFAULTS["rr_route_patterns"]
        hit = lambda cmd: any(re.search(p, cmd) for p in pats)               # noqa: E731
        for cmd, want in (("npm run check:ui-mirror-coverage", True), ("npm run check:ui-tokens", True),
                          ("npm run check:ui", False), ("npm run check:ui:fast", False),
                          ("npm run check:e2e", False), ("npm run check:links", True)):
            with self.subTest(cmd=cmd):
                self.assertEqual(hit(cmd), want)

    def test_build_shape_and_outputs_map(self):
        for argv, want in ((["npm", "run", "build"], True), (["npm", "--prefix", "server", "run", "build"], True),
                           (["pnpm", "run", "build"], True), (["npm", "run", "build:prod"], False),
                           (["npm", "run", "dev"], False), (["docker", "build", "."], False),
                           (["npx", "tsc", "-p", "tsconfig.json"], False)):
            with self.subTest(argv=argv):
                self.assertEqual(rd_pool.is_build(argv), want)
        for text, want in (("set -e; npm --prefix a test; npm --prefix a run build", True), ("npm test && npm run build", True),
                           ("npx tsc --noEmit\nnpm run build", True), ("cd client && npm run build", False),
                           ("set -e; cd client; NODE_ENV=production npm run build", False), ("npm run build", False),
                           ("npm test", False)):
            with self.subTest(text=text):
                self.assertEqual(rd_pool.build_in_bundle(["bash", "-c", text]), want)
        self.assertFalse(rd_pool.build_in_bundle(["npm", "run", "build"]))
        self.assertEqual(rd_pool.build_pkg_dir("server", ["npm", "run", "build"]), "server")
        self.assertEqual(rd_pool.build_pkg_dir("", ["npm", "--prefix", "client", "run", "build"]), "client")
        self.assertEqual(rd_pool.build_pkg_dir("server", ["npm", "--prefix=../admin-client", "run", "build"]),
                         "admin-client")
        self.assertIsNone(rd_pool.build_pkg_dir("", ["npm", "--prefix", "../x", "run", "build"]))
        cfg = {}
        self.assertEqual(rd_pool.outputs_for(cfg, "dentall.ab12cd34", "server"), ["server/dist"])
        self.assertEqual(rd_pool.outputs_for(cfg, "dentall.ab12cd34", "admin-client"), ["admin-client/dist"])
        self.assertEqual(rd_pool.outputs_for(cfg, "dentall.ab12cd34", ""), [])
        self.assertEqual(rd_pool.outputs_for(cfg, "other.ab12cd34", "server"), [])
        cfg = {"rr_outputs": {"wt.1234abcd": {"": ["dist", "../x", ".git/y"]}}}
        self.assertEqual(rd_pool.outputs_for(cfg, "wt.1234abcd", ""), ["dist"])   # unsafe paths dropped


class PlanUnit(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="pool-", dir=rdmods.TEST_HOME)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.fleet = os.path.join(self.d, "fleet.json")
        self.cfg = dict(rd_common.DEFAULTS, fleet_path=self.fleet)

    def plan(self, machines, answers, job=None, top=None, **kw):
        write_fleet(self.fleet, machines)
        if top:                      # top-level fleet.json keys
            with open(self.fleet) as f:
                doc = dict(json.load(f), **top)
            with open(self.fleet, "w") as f:
                json.dump(doc, f)

        def fake(host, req, timeout):
            a = answers.get(host.cfg["host"])
            return (dict(a), 0.01) if a is not None else (None, "down")
        with mock.patch.object(rd_pool, "probe_one", side_effect=fake) as m:
            p = rd_pool.plan(self.cfg, job or rd_pool.classify(["npx", "vitest", "run"]), **kw)
        return p, m

    def names(self, p):
        return [h.name for h in p.hosts]

    def test_a_db_job_that_opens_a_browser_prefers_a_worker_that_has_one(self):
        ms = [dict(worker("vm", 2.0), classes=["db"]), dict(worker("mac", 1.0), classes=["db", "browser"])]
        job = dict(rd_pool.classify(["npm", "run", "test:db"]), opens_browser=True)
        p, _ = self.plan(ms, {"vm": probe(), "mac": probe()}, job=job)
        self.assertEqual(self.names(p), ["mac"])
        p, _ = self.plan(ms, {"vm": probe()}, job=job)
        self.assertEqual(self.names(p)[0], "vm")
        p, _ = self.plan(ms, {"vm": probe(), "mac": probe()}, job=dict(job, opens_browser=False))
        self.assertEqual(self.names(p)[0], "vm")

    def test_a_db_job_that_opens_a_browser_waits_for_a_browser_machine_that_refuses_for_now(self):
        ms = [dict(worker("vm", 2.0), classes=["db"]), dict(worker("mac", 1.0), classes=["db", "browser"])]
        job = dict(rd_pool.classify(["npm", "run", "test:db"]), opens_browser=True)
        for refusal in ({"paused": True}, {"slots_cap": 0}):
            p, _ = self.plan(ms, {"vm": probe(), "mac": dict(probe(), **refusal)}, job=job)
            self.assertEqual(self.names(p), ["mac"], refusal)
        p, _ = self.plan(ms, {"vm": probe(), "mac": dict(probe(), share="off")}, job=job)
        self.assertEqual(self.names(p)[0], "vm")

    def test_fastest_free_first_ties(self):
        p, _ = self.plan([worker("fast", 1.0), worker("slow", 0.5)],
                         {"fast": probe(), "slow": probe()})
        self.assertEqual(self.names(p), ["fast", "slow"])
        self.assertTrue(p.pool)
        # no per-host short waits any more: host_loop gives each attempt what is left of rr_wait_min
        self.assertNotIn("rr_wait_min", {k for h in p.hosts for k in h.cfg if h.cfg[k] != self.cfg.get(k)})
        self.assertEqual(p.hosts[0].cfg["host"], "fast")
        self.assertEqual(p.hosts[0].cfg["rr_slots"], 2)            # fleet max_slots
        # load counts: a loaded fast worker loses to an idle slow one
        p, _ = self.plan([worker("fast", 1.0), worker("slow", 0.5)],
                         {"fast": probe(load=8, ncpu=4), "slow": probe()})
        self.assertEqual(self.names(p), ["slow", "fast"])
        # live speed (~/rr/speed) beats the fleet entry's
        p, _ = self.plan([worker("a", 1.0), worker("b", 0.5)], {"a": probe(), "b": probe(speed=2.0)})
        self.assertEqual(self.names(p), ["b", "a"])

    def test_not_leaves_the_named_workers_out_and_the_pool_picks_among_the_rest(self):
        ms = [worker("a", 1.0), worker("b", 2.0), worker("c", 0.5), dict(worker("gone"), enabled=False)]
        ans = {"a": probe(), "b": probe(), "c": probe()}
        self.cfg["rr_not"] = ["b", "gone"]           # a disabled machine's name is accepted, not a typo
        p, m = self.plan(ms, ans)
        self.assertEqual(self.names(p), ["a", "c"])
        self.assertTrue(p.pool)
        self.assertNotIn("b", [c[0][0].name for c in m.call_args_list])      # never even probed
        for avoid, force, why in ((["nosuch"], None, "no worker named 'nosuch'"),
                                  (["a", "b", "c"], None, "leaves no worker"),
                                  (["a"], "a", "contradict")):
            self.cfg["rr_not"] = avoid
            with self.assertRaisesRegex(ValueError, why):
                self.plan(ms, ans, force=force)
        self.cfg["rr_not"] = ["a", "c"]              # one left: still a probed pool, never an unchecked pin
        p, m = self.plan(ms, ans)
        self.assertEqual((self.names(p), p.pool, m.call_count), (["b"], True, 1))
        self.cfg["rr_not"] = ["a"]                    # a pin that does not clash still works
        p, _ = self.plan(ms, ans, force="c")
        self.assertEqual(self.names(p), ["c"])

    def test_cont_request_follows_the_switch(self):
        for aware, want in ((1, True), (0, False)):
            self.cfg["rr_cont_aware"] = aware
            _, m = self.plan([worker("a"), worker("b")], {"a": probe(), "b": probe()})
            self.assertEqual("cont" in m.call_args[0][1], want)

    def test_optional_worker_never_wins_a_tie_but_wins_when_clearly_faster(self):
        """The Air (optional) vs hp: same speed -> hp first; a little faster (< 15 %) -> still hp; clearly
        faster -> the Air. rr_optional_margin 0 = a plain eta race again."""
        fleet = lambda air: [dict(worker("air", air), optional=True), worker("hp", 1.0)]   # noqa: E731
        for air, first in ((1.0, "hp"), (1.1, "hp"), (1.5, "air")):
            p, _ = self.plan(fleet(air), {"air": probe(), "hp": probe()})
            self.assertEqual(self.names(p)[0], first, air)
        p, _ = self.plan(list(reversed(fleet(1.0))), {"air": probe(), "hp": probe()})
        self.assertEqual(self.names(p)[0], "hp")                     # not fleet order: the margin
        self.cfg["rr_optional_margin"] = 0
        p, _ = self.plan(fleet(1.1), {"air": probe(), "hp": probe()})
        self.assertEqual(self.names(p)[0], "air")

    def test_a_mac_under_memory_pressure_is_paused_and_its_room_counts(self):
        """Probe paused (macOS memory pressure): state paused, no eta, ranked with the off ones. mem_room_mb
        (the RAM cap / free-memory floor): a job that does not fit is low-mem there."""
        p, _ = self.plan([worker("mac", 3.0), worker("hp", 1.0)],
                         {"mac": dict(probe(), paused="pressure"), "hp": probe(slots_busy=2, slots_cap=2)})
        st = {h.name: (h.state, h.eta) for h in p.hosts}
        self.assertEqual(st["mac"], ("paused", None))
        self.assertEqual(self.names(p), ["hp", "mac"])
        lines = rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p)
        p, _ = self.plan([worker("mac", 3.0), worker("hp", 1.0)],
                         {"mac": dict(probe(), share="custom", mem_room_mb=1500), "hp": probe()})
        self.assertEqual({h.name: h.state for h in p.hosts}["mac"], "low-mem")   # a vitest job needs 2 GB
        self.assertEqual(self.names(p), ["hp", "mac"])
        p, _ = self.plan([worker("mac", 3.0), worker("hp", 1.0)],
                         {"mac": dict(probe(), share="custom", mem_room_mb=6000), "hp": probe()})
        self.assertEqual(self.names(p)[0], "mac")
        p, _ = self.plan([worker("mac", 3.0)], {"mac": dict(probe(), paused="pressure")}, probe=True)
        self.assertIn("pick: mac (its owner's Mac needs its memory now: nothing starts there)",
                      rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p))
        self.assertTrue(lines)

    def test_this_machine_is_never_its_own_pool_worker(self):
        """An agent on the Air never sends its jobs to the Air's own worker: a fleet worker whose ip is one
        of this machine's addresses is left out of its pool (rd_pool.is_self)."""
        me, others = dict(worker("air"), ip="100.100.204.127"), [worker("hp"), worker("lap")]
        answers = {"air": probe(), "hp": probe(), "lap": probe()}
        os.environ["RR_SELF_IPS"] = "100.100.204.127"
        try:
            p, m = self.plan([me] + others, answers)
            self.assertEqual(sorted(self.names(p)), ["hp", "lap"])
            self.assertEqual(sorted(c.args[0].name for c in m.call_args_list), ["hp", "lap"])   # never probed
            with self.assertRaisesRegex(ValueError, "this machine itself"):
                rd_pool.pick_hosts(self.cfg, force="air")
        finally:
            os.environ["RR_SELF_IPS"] = ""
        p, _ = self.plan([me] + others, answers)                                    # elsewhere: a worker
        self.assertEqual(sorted(self.names(p)), ["air", "hp", "lap"])
        self.assertFalse(any(rd_pool.is_own(h) for h in p.hosts))
        # the real check: a UDP bind to the address (nothing is sent)
        os.environ.pop("RR_SELF_IPS")
        try:
            self.assertTrue(rd_pool.is_self({"ip": "127.0.0.1"}))
            self.assertFalse(rd_pool.is_self({"ip": "192.0.2.77"}))                  # TEST-NET: never ours
            self.assertFalse(rd_pool.is_self({"ip": ""}))
        finally:
            os.environ["RR_SELF_IPS"] = ""

    def share(self, text):
        """Point this machine's share switch (rd_pool.self_share) at a temp file with `text` (None: no file)."""
        f = os.path.join(self.d, "share")
        if text is not None:
            with open(f, "w") as fh:
                fh.write(text + "\n")
        old = os.environ.get("RR_SHARE_FILE")
        os.environ["RR_SHARE_FILE"] = f
        self.addCleanup(lambda: os.environ.__setitem__("RR_SHARE_FILE", old) if old is not None
                        else os.environ.pop("RR_SHARE_FILE", None))
        return f

    def test_own_worker_with_sharing_on_takes_its_own_jobs_first(self):
        """Owner 2026-11-21: a Mac that is a worker with its share switch on runs its own agents' jobs on its
        own capped worker first (probed over ssh like any), with no optional margin and winning a tie; db jobs
        still go to a worker that takes db; off / no file / unreadable = left out, with the reason shown."""
        me = dict(worker("air", 1.0), ip="100.100.204.127", optional=True,
                  classes=["light", "normal", "heavy", "build"])
        others = [dict(worker("hp", 1.0), classes=["light", "normal", "db", "heavy"])]
        answers = {"air": probe(share="high"), "hp": probe()}
        os.environ["RR_SELF_IPS"] = "100.100.204.127"
        self.addCleanup(os.environ.__setitem__, "RR_SELF_IPS", "")
        for text in ("high", "low", "cpu=50 ram=8"):
            self.share(text)
            p, m = self.plan([me] + others, answers)
            self.assertEqual(self.names(p), ["air", "hp"], text)          # a tie: self first, no +15 %
            self.assertTrue(rd_pool.is_own(p.hosts[0]))
            self.assertEqual(sorted(c.args[0].name for c in m.call_args_list), ["air", "hp"])   # probed
            self.assertEqual(p.self_skip, [])
        where = "\n".join(rd_pool.where_report(self.cfg, rd_pool.classify(["npx", "vitest", "run"]), p))
        self.assertIn("this Mac's own worker (sharing on)", where)
        # free: first even when another worker is faster, and an auto vitest shard plan sends nothing away
        p, _ = self.plan([me] + [dict(others[0], speed=3.0)], answers)
        self.assertEqual(self.names(p), ["air", "hp"])
        self.assertIsNone(rd_pool.shard_assign(self.cfg, p, rd_pool.classify(["npx", "vitest", "run"])))
        # its own slots full: no margin either way - a faster pool worker takes it, a tie stays here
        full = {"air": probe(slots_busy=2, share="high"), "hp": probe()}
        p, _ = self.plan([me] + [dict(others[0], speed=3.0)], full)
        self.assertEqual(self.names(p)[0], "hp")
        # its runner (the probe, as rd) does not read sharing as on: left out, caps could not apply
        p, _ = self.plan([me] + others, {"air": probe(share="max"), "hp": probe()})
        self.assertEqual(self.names(p), ["hp"])
        self.assertIn("its runner reads sharing as max", dict((h.name, w) for h, w in p.ineligible)["air"])
        # a db job from this Mac: never its own worker, even when its fleet entry would take db
        db = rd_pool.classify(["npm", "run", "test:db"])
        self.assertEqual(db["cls"], "db")
        for m_ in (me, {k: v for k, v in me.items() if k != "classes"}):
            p, _ = self.plan([m_] + others, answers, job=db)
            self.assertEqual(self.names(p), ["hp"])
            self.assertIn("never takes its own db jobs", dict((h.name, w) for h, w in p.ineligible)["air"])
        # forced onto itself while sharing is on: allowed
        self.assertEqual([h.name for h in rd_pool.pick_hosts(self.cfg, force="air")[0]], ["air"])
        # off, no share file, unreadable (a symlink): left out of the plan, never probed, the reason shown
        for text, why in (("off", "is off"), (None, "is not set"), ("symlink", "is off")):
            f = self.share(None if text == "symlink" else text)
            if os.path.lexists(f):
                os.remove(f)
            if text == "symlink":
                os.symlink(os.path.join(self.d, "elsewhere"), f)
            elif text is not None:
                with open(f, "w") as fh:
                    fh.write(text + "\n")
            p, m = self.plan([me] + others, answers, probe=True)
            self.assertEqual(self.names(p), ["hp"], text)
            self.assertEqual(sorted(c.args[0].name for c in m.call_args_list), ["hp"])
            self.assertEqual([n for n, _ in p.self_skip], ["air"])
            self.assertIn(why, p.self_skip[0][1])
            where = "\n".join(rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p))
            self.assertIn("this Mac's own worker: sharing %s" % why, where)
            with self.assertRaisesRegex(ValueError, "air is this machine itself: this Mac's own worker"):
                rd_pool.pick_hosts(self.cfg, force="air")

    def test_a_ram_cap_with_no_heavy_slot_makes_the_worker_heavy_ineligible(self):
        """fleet heavy_slots 1, but the share level's RAM cap (under 6 GB) leaves heavy_cap 0 in the probe: the
        same hard rule as fleet heavy_slots 0, so no heavy job ever queues there."""
        heavy = rd_pool.classify(["npx", "tsc", "--noEmit"])
        p, _ = self.plan([dict(worker("air", 3.0), optional=True), worker("hp", 1.0)],
                         {"air": dict(probe(heavy_cap=0), share="custom", mem_room_mb=4000), "hp": probe()}, job=heavy)
        self.assertEqual(self.names(p), ["hp"])
        self.assertEqual([(h.name, w) for h, w in p.ineligible],
                         [("air", "has no heavy-job slot now (its share level's RAM cap is under 6 GB)")])
        p, _ = self.plan([dict(worker("air", 3.0), optional=True), worker("hp", 1.0)],
                         {"air": dict(probe(heavy_cap=0), share="custom"), "hp": probe()})
        self.assertIn("air", self.names(p))                               # a normal job still goes there

    def test_warm_slower_worker_beats_cold_faster_one(self):
        p, _ = self.plan([worker("fast", 1.0), worker("slow", 0.7)],
                         {"fast": probe(warm_git=0, warm_deps=0), "slow": probe()})
        self.assertEqual(self.names(p), ["slow", "fast"])          # 1.0*0.3 < 0.7
        p, _ = self.plan([worker("fast", 1.0), worker("slow", 0.7)],
                         {"fast": probe(warm_deps=0), "slow": probe(warm_deps=0)})
        self.assertEqual(self.names(p), ["fast", "slow"])

    def test_heavy_needs_memory_and_a_heavy_slot(self):
        heavy = rd_pool.classify(["npx", "tsc", "--noEmit"])
        # b's one heavy slot is held by a run that just started: c (free) finishes first
        p, _ = self.plan([worker("a", 1.0), worker("b", 0.5), worker("c", 0.4)],
                         {"a": probe(mem_mb=4000), "b": dict(probe(slots_busy=1, heavy_busy=1), ages=[1]), "c": probe()},
                         job=heavy)
        self.assertEqual(self.names(p)[0], "c")
        st = {h.name: h.state for h in p.hosts}
        self.assertEqual(st, {"a": "low-mem", "b": "busy", "c": "free"})
        # a worker with no heavy slot at all (heavy_slots 0) never takes a heavy job
        p, _ = self.plan([worker("a", 1.0, heavy_slots=0), worker("b", 0.5)],
                         {"a": probe(heavy_cap=0), "b": probe()}, job=heavy)
        self.assertEqual(self.names(p), ["b"])
        self.assertEqual([(h.name, w) for h, w in p.ineligible], [("a", "has no heavy-job slot (heavy_slots 0)")])
        # ...also from fleet.json alone: a worker that did not answer, and an unprobed one-worker plan
        p, _ = self.plan([worker("a", 1.0, heavy_slots=0), worker("b", 0.5)], {"b": probe()}, job=heavy)
        self.assertEqual((self.names(p), [h.name for h, _ in p.ineligible]), (["b"], ["a"]))
        p, m = self.plan([worker("a", 1.0, heavy_slots=0)], {}, job=heavy)
        self.assertFalse(m.called)                                  # one worker: no probe
        self.assertEqual((p.hosts, [w for _, w in p.ineligible]), ([], ["has no heavy-job slot (heavy_slots 0)"]))
        p, _ = self.plan([worker("a", 1.0, heavy_slots=0)], {}, job=rd_pool.classify(["npm", "run", "lint"]))
        self.assertEqual(self.names(p), ["a"])                      # other classes still go there
        # ... yet the same small-memory host takes a light job
        p, _ = self.plan([worker("a", 1.0), worker("b", 0.5)], {"a": probe(mem_mb=4000), "b": probe()},
                         job=rd_pool.classify(["npm", "run", "lint"]))
        self.assertEqual(self.names(p), ["a", "b"])

    def test_all_busy_waits_on_the_biggest_and_light_jobs_may_go_local(self):
        busy = {"a": probe(slots_cap=1, slots_busy=1), "b": probe(slots_cap=4, slots_busy=4)}
        ms = [worker("a", 1.0, max_slots=1), worker("b", 0.5, max_slots=4)]
        with mock.patch.object(rd_pool, "local_free_gb", return_value=10.0):
            p, _ = self.plan(ms, busy)                           # normal: queue, never local
            # wait host = the soonest finish: a (1 slot, T 60 s: ~30 s queue + 60) beats b (4 slots
            # at speed 0.5, T 120 s: ~24 s queue + 120)
            self.assertEqual(self.names(p), ["a", "b"])
            # the holders' ages count: a's holder just started (59 s left), b's is nearly done
            same = [worker("a", 1.0, max_slots=1), worker("b", 1.0, max_slots=1)]
            one = probe(slots_cap=1, slots_busy=1)
            p, _ = self.plan(same, {"a": dict(one, ages=[1]), "b": dict(one, ages=[55])})
            self.assertEqual(self.names(p), ["b", "a"])
            self.assertEqual([h.state for h in p.hosts], ["busy", "busy"])
            # b's holder held 55 s of a typical 60 x 1.3 = 78 s: 23 s left by its median, but one that has
            # run that long has at least QUEUE_AGE_K x its age left (long runs have long tails)
            self.assertAlmostEqual(p.hosts[0].queue_s, 55.0 * rd_pool.QUEUE_AGE_K)
            self.assertIsNone(p.local_after_s)
            p, _ = self.plan(ms, busy, job=rd_pool.classify(["npm", "run", "lint"]))
            self.assertEqual(p.local_after_s, rd_pool.LOCAL_AFTER_S)
            p, _ = self.plan(ms, busy, job=rd_pool.classify(["npx", "tsc", "--noEmit"]))
            self.assertIsNone(p.local_after_s)
        with mock.patch.object(rd_pool, "local_free_gb", return_value=3.0):
            p, _ = self.plan(ms, busy, job=rd_pool.classify(["npm", "run", "lint"]))
            self.assertIsNone(p.local_after_s)                      # the laptop is short on memory
        with mock.patch.object(rd_pool, "local_free_gb", return_value=10.0), \
                mock.patch.dict(os.environ, {"RRUN_STRICT": "1"}):
            p, _ = self.plan(ms, busy, job=rd_pool.classify(["npm", "run", "lint"]))
            self.assertIsNone(p.local_after_s)                      # strict: it may never run here, so it queues

    def test_dead_workers_are_left_out_or_go_last(self):
        ms = [worker("a", 1.0), worker("b", 0.2)]
        p, _ = self.plan(ms, {"b": probe(slots_cap=1, slots_busy=1, mem_mb=200)})   # b cannot take it: a is kept
        self.assertEqual(self.names(p), ["b", "a"])
        self.assertEqual(p.hosts[1].state, "down")
        p, _ = self.plan(ms, {"b": probe()})
        self.assertEqual((self.names(p), [(h.name, h.state) for h in p.away]), (["b"], [("a", "down")]))
        lines = rd_pool.where_report(self.cfg, rd_pool.classify(["npx", "vitest", "run"]), p)
        self.assertIn("pick: b", lines[-1])

    def test_one_worker_or_no_fleet_is_the_old_single_host(self):
        p, m = self.plan([worker("only", 0.3, max_slots=3), worker("off", enabled=False)], {})
        self.assertEqual(m.call_count, 0)                         # nothing probed
        self.assertEqual(self.names(p), ["only"])
        self.assertFalse(p.pool)
        self.assertEqual(p.hosts[0].cfg["host"], "only")
        self.assertEqual(p.hosts[0].cfg["rr_wait_min"], self.cfg["rr_wait_min"])
        os.unlink(self.fleet)
        p = rd_pool.plan(self.cfg, rd_pool.classify(["true"]))
        self.assertEqual([(h.name, h.cfg["host"]) for h in p.hosts], [("mini", self.cfg["host"])])
        with open(self.fleet, "w") as f:
            f.write("{broken")
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            p = rd_pool.plan(self.cfg, rd_pool.classify(["true"]))  # unusable fleet: noted, cfg host
        self.assertEqual(self.names(p), ["mini"])
        self.assertIn("fleet.json unusable", err.getvalue())

    def test_share_off_worker_is_off_and_tried_last(self):
        p, _ = self.plan([worker("big", 3.0, max_slots=8), worker("a", 1.0), worker("b", 0.5)],
                         {"big": probe(slots_cap=8, share="off"), "a": probe(slots_cap=1, slots_busy=1)})
        self.assertEqual(self.names(p), ["a", "big"])                 # busy, then off; the down one is left out
        self.assertEqual({h.name: h.state for h in p.hosts + p.away}, {"big": "off", "a": "busy", "b": "down"})
        self.assertIsNone(p.hosts[1].eta)
        lines = rd_pool.where_report(self.cfg, rd_pool.classify(["npx", "vitest", "run"]), p)
        self.assertRegex("\n".join(lines), r"\nbig +big +off .* off\n")
        p, _ = self.plan([worker("big", 3.0, max_slots=8), worker("a", 1.0)],
                         {"big": probe(slots_cap=8), "a": probe()})
        self.assertEqual(self.names(p), ["big", "a"])                 # sharing again: first
        p, _ = self.plan([worker("big"), worker("a")], {"big": probe(share="off"), "a": probe(share="off")})
        lines = rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p)
        self.assertIn("owner turned sharing off", lines[-1])

    def test_force_host(self):
        p, m = self.plan([worker("a"), worker("b")], {}, force="b")
        self.assertEqual((self.names(p), m.call_count, p.pool), (["b"], 0, False))
        with self.assertRaises(ValueError):
            self.plan([worker("a"), worker("b")], {}, force="zz")


# A fake `ssh` for DownMemo: argv[-2] is the host; its mode comes from MODES (a JSON file).
FAKE_PROBE_SSH = r"""#!/usr/bin/env python3
import json, sys, time
host = sys.argv[-2]
sys.stdin.read()
with open(MODES) as f:
    mode = json.load(f).get(host, "up")
with open(MODES + ".log", "a") as f:
    f.write(host + "\n")
if mode == "hang":
    time.sleep(30)
if mode == "unreachable":
    sys.stderr.write("ssh: connect to host %s port 22: Operation timed out\n" % host)
    sys.exit(255)
if mode == "sshd-busy":                        # MaxStartups: connected, then dropped - not down
    sys.stderr.write("kex_exchange_identification: read: Connection reset by peer\n")
    sys.exit(255)
if mode == "closed":
    sys.stderr.write("Connection closed by 100.64.0.9 port 22\n")
    sys.exit(255)
if mode == "perl-died":                        # the worker answered: its probe failed
    sys.stderr.write("malformed JSON string at -e line 12.\n")
    sys.exit(255)
print(json.dumps(json.loads(mode) if mode.startswith("{") else
                 {"slots_cap": 2, "slots_busy": 0, "mem_avail_mb": 16000, "load1": 0, "ncpu": 4,
                  "warm_git": 1, "warm_deps": 1, "share": "max"}))
"""


class DownMemo(unittest.TestCase):
    """A worker that does not answer is remembered (STATE_DIR/down/<alias>.json) and not probed again
    until its backoff ends; any answer clears it. Real probe_one over a fake ssh."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="down-", dir=rdmods.TEST_HOME)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.fleet = os.path.join(self.d, "fleet.json")
        self.cfg = dict(rd_common.DEFAULTS, fleet_path=self.fleet, rr_probe_timeout_s=0.6)
        self.modes = os.path.join(self.d, "modes.json")
        ssh = os.path.join(self.d, "ssh")
        test_run.wfile(ssh, FAKE_PROBE_SSH.replace("MODES", repr(self.modes)), 0o755)
        for p in (mock.patch.object(rd_common, "STATE_DIR", os.path.join(self.d, "state")),
                  mock.patch.object(rd_pool, "ssh_base", lambda: [ssh])):
            p.start()
            self.addCleanup(p.stop)
        write_fleet(self.fleet, [worker("a"), worker("b")])

    def plan(self, modes, **kw):
        with open(self.modes, "w") as f:
            json.dump(modes, f)
        open(self.modes + ".log", "w").close()
        t = time.monotonic()
        p = rd_pool.plan(self.cfg, rd_pool.classify(["npx", "vitest", "run"]), **kw)
        with open(self.modes + ".log") as f:
            probed = sorted(f.read().split())
        return p, time.monotonic() - t, probed

    def host(self, name):
        return rd_pool.Host(name, {"host": name})

    def test_unanswering_host_is_skipped_next_time_without_its_timeout(self):
        p, took, probed = self.plan({"b": "hang"})
        self.assertEqual((probed, took >= 0.6), (["a", "b"], True))           # the first job pays it
        self.assertEqual(([h.name for h in p.hosts], [h.name for h in p.away]), (["a"], ["b"]))
        self.assertEqual(rd_pool.down_memo(self.host("b"))["n"], 1)
        p, took, probed = self.plan({"b": "hang"})
        self.assertEqual(probed, ["a"])                                       # b: not probed at all
        self.assertLess(took, 0.5)
        b = next(h for h in p.away if h.name == "b")
        self.assertEqual((b.state, b.probe), ("down", None))
        self.assertRegex(b.why, r"^skipped, not answering since \d\d:\d\d; next check in (59|60)s$")
        row = next(x for x in rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p) if x.startswith("b "))
        self.assertRegex(row, r"\bdown\b.*\(skipped, not answering since \d\d:\d\d; next check in \d+s; not tried\)$")
        # ssh's own connect failure (exit 255) is a no-answer too
        p, _, _ = self.plan({"a": "unreachable"})
        self.assertEqual(rd_pool.down_memo(self.host("a"))["n"], 1)

    def test_backoff_is_60_then_120_seconds(self):
        self.assertEqual([rd_pool.down_ttl(n) for n in range(1, 6)], [60, 120, 120, 120, 120])
        h, t0 = self.host("b"), 1_800_000_000
        rd_pool.mark_down(h, now=t0)
        self.assertEqual(rd_pool.down_memo(h, now=t0)["until"], t0 + 60)
        for k in range(1, 3):
            rd_pool.mark_down(h, now=t0 + 1000 * k)
        m = rd_pool.down_memo(h, now=t0 + 2000)
        self.assertEqual((m["n"], m["since"], m["last"], m["until"]), (3, t0, t0 + 2000, t0 + 2120))
        self.assertIsNotNone(rd_pool.down_memo(h, now=t0 + 2119))
        self.assertIsNone(rd_pool.down_memo(h, now=t0 + 2120))                # expired: probe it again
        self.assertIsNone(rd_pool.down_memo(h, now=t0 + 1000))                # clock went back: probe
        with open(rd_pool.down_path(h)) as f:                                 # whole JSON (atomic write)
            self.assertEqual(json.load(f)["n"], 3)
        # after the TTL the next job probes it; still no answer -> n + 1, a longer skip
        with open(rd_pool.down_path(h), "w") as f:
            json.dump({"since": time.time() - 900, "last": time.time() - 121, "n": 3}, f)
        _, _, probed = self.plan({"b": "hang"})
        self.assertEqual(probed, ["a", "b"])
        m = rd_pool.down_memo(h)
        self.assertEqual((m["n"], round(m["until"] - m["last"])), (4, 120))

    def test_memo_clears_the_moment_the_host_answers(self):
        h = self.host("b")
        with open(self.modes, "w") as f:
            json.dump({}, f)
        rd_pool.mark_down(h, now=time.time() - 120)                           # n=1: expired
        self.assertIsNone(rd_pool.down_memo(h))
        p, _, probed = self.plan({})
        self.assertEqual(probed, ["a", "b"])
        self.assertFalse(os.path.exists(rd_pool.down_path(h)))
        self.assertEqual({x.state for x in p.hosts}, {"free"})
        # the next outage starts over at 60 s
        self.plan({"b": "unreachable"})
        self.assertEqual(rd_pool.down_memo(h)["n"], 1)

    def test_a_busy_or_failing_answer_is_not_down(self):
        busy = json.dumps({"slots_cap": 2, "slots_busy": 2, "mem_avail_mb": 16000, "load1": 3, "ncpu": 4,
                           "warm_git": 1, "warm_deps": 1, "share": "max"})
        h = self.host("b")
        rd_pool.mark_down(h, now=time.time() - 120)
        p, _, _ = self.plan({"b": busy})
        self.assertEqual(next(x.state for x in p.hosts if x.name == "b"), "busy")
        self.assertFalse(os.path.exists(rd_pool.down_path(h)))                # an answer clears it
        p, _, _ = self.plan({"b": "perl-died"})                               # answered with an error
        self.assertEqual(next(x.state for x in p.away if x.name == "b"), "down")
        self.assertFalse(os.path.exists(rd_pool.down_path(h)))
        _, _, probed = self.plan({"b": "perl-died"})
        self.assertEqual(probed, ["a", "b"])                                  # still probed every job
        for mode in ("sshd-busy", "closed"):                                  # past the connect: not down
            with self.subTest(mode=mode):
                self.plan({"b": mode})
                self.assertFalse(os.path.exists(rd_pool.down_path(h)))

    def test_most_workers_silent_at_once_is_this_macs_link_so_they_are_asked_again_and_never_skipped(self):
        """12-26 18:50: the Air's own connection stalled, 7 of 12 workers missed one probe and every job skipped
        them for minutes. "blip" answers the second time."""
        for names, silent, back, asked, marked in (
                ("abcde", "abc", True, "abcdeabc", ""), ("abcde", "abc", False, "abcdeabc", ""),
                ("abcde", "ab", False, "abcde", "ab"), ("abcdefg", "abc", False, "abcdefg", "abc")):
            with self.subTest(names=names, silent=silent, back=back):
                hosts, seen, lock = [self.host("own-" + n) for n in names], [], threading.Lock()

                def probe_one(h, req, timeout):
                    n = h.name[-1]
                    with lock:
                        again = n in seen
                        seen.append(n)
                    if n in silent and not (back and again):
                        return None, rd_pool.NoAnswer("no answer in 6.0 s")
                    return {"slots": 1}, 0.1
                with mock.patch.object(rd_pool, "probe_one", probe_one), \
                        mock.patch.object(rd_pool, "OWN_LINK_RETRY_S", 0):
                    rd_pool.probe_all(hosts, lambda h: {}, 1)
                self.assertEqual(sorted(seen), sorted(asked))
                self.assertEqual([h.name[-1] for h in hosts if h.probe is None], [] if back else list(silent))
                self.assertEqual("".join(h.name[-1] for h in hosts if rd_pool.down_memo(h)), marked)
                for h in hosts:
                    rd_pool.clear_down(h)

    def test_memos_of_most_workers_from_one_moment_are_not_believed(self):
        """An rrun that started before own_link_down still writes one per worker when this Mac's link stalls."""
        for n, ages, believed in ((3, (5, 5, 6), False), (3, (5, 30, 55), True), (2, (5, 5), True)):
            with self.subTest(n=n, ages=ages):
                hosts, now = [self.host("memo-%d" % i) for i in range(5)], time.time()
                for h, age in zip(hosts, ages):
                    rd_pool.mark_down(h, now=now - age)
                with mock.patch.object(rd_pool, "probe_one", lambda h, req, timeout: ({"slots": 1}, 0.1)):
                    rd_pool.probe_all(hosts, lambda h: {}, 1)
                self.assertEqual(sum(h.probe is None for h in hosts), n if believed else 0)
                for h in hosts:
                    rd_pool.clear_down(h)

    def test_where_probes_every_host_and_updates_the_memos(self):
        a, b = self.host("a"), self.host("b")
        rd_pool.mark_down(a)                                                  # fresh memos for both
        rd_pool.mark_down(b)
        p, took, probed = self.plan({"b": "hang"}, probe=True, fresh=True)
        self.assertEqual(probed, ["a", "b"])                                  # nothing skipped
        self.assertFalse(os.path.exists(rd_pool.down_path(a)))                # a answered: cleared
        self.assertEqual(rd_pool.down_memo(b)["n"], 2)                        # b: refreshed, backed off
        hb = next(x for x in p.away if x.name == "b")
        self.assertEqual(hb.why, "no answer in 0.6 s; jobs skip it for 120s")
        _, _, probed = self.plan({"b": "hang"})                               # the next job keeps the memo
        self.assertEqual(probed, ["a"])

    def test_optional_worker_that_is_down_is_left_out_quietly(self):
        write_fleet(self.fleet, [worker("a"), dict(worker("b"), optional=True), worker("c")])
        p, _, _ = self.plan({"b": "unreachable", "c": "unreachable"})
        self.assertEqual([h.name for h in p.hosts], ["a"])
        self.assertEqual(sorted(h.name for h in p.away), ["b", "c"])
        p, _, probed = self.plan({"b": "unreachable", "c": "unreachable"})
        self.assertEqual(probed, ["a"])
        lines = rd_pool.where_report(self.cfg, rd_pool.classify(["true"]), p)
        row = next(x for x in lines if x.startswith("b "))
        self.assertRegex(row, r"\bdown\b +\(skipped, not answering since \d\d:\d\d; next check in \d+s; "
                              r"optional: not tried\)$")
        # an optional worker that answers is a normal candidate; one that is the only host stays
        shutil.rmtree(os.path.join(rd_common.STATE_DIR, "down"))             # the memos ran out
        p, _, _ = self.plan({})
        self.assertEqual((sorted(h.name for h in p.hosts), p.away), (["a", "b", "c"], []))
        write_fleet(self.fleet, [dict(worker("b"), optional=True)])
        p, _, _ = self.plan({"b": "unreachable"}, probe=True)
        self.assertEqual(([h.name for h in p.hosts], p.away), (["b"], []))
        # kept too while no other worker could take the job (share off / down / short of memory)
        off = json.dumps({"slots_cap": 2, "slots_busy": 0, "mem_avail_mb": 16000, "load1": 0, "ncpu": 4,
                          "warm_git": 1, "warm_deps": 1, "share": "off"})
        write_fleet(self.fleet, [worker("a"), dict(worker("b"), optional=True), worker("c")])
        shutil.rmtree(os.path.join(rd_common.STATE_DIR, "down"))
        p, _, _ = self.plan({"a": off, "b": "unreachable", "c": "unreachable"})
        self.assertEqual((sorted(h.name for h in p.hosts), p.away), (["a", "b", "c"], []))

    def test_a_busy_worker_with_no_eta_never_drops_the_optional_fallback(self):
        """2026-11-21 review: a worker that answers "busy" with no eta (every slot taken AND under the
        job's memory need, or no slot of its kind at all) cannot take the job, so a down optional worker
        is kept: plan() never leaves "nowhere to go" while an eligible worker exists. A busy worker with
        a real queue still lets the away one drop."""
        base = {"slots_cap": 1, "slots_busy": 1, "mem_avail_mb": 16000, "load1": 0, "ncpu": 4,
                "warm_git": 1, "warm_deps": 0, "ages": [5]}
        write_fleet(self.fleet, [worker("a"), dict(worker("b"), optional=True)])
        for name, a in (("full and short of memory", dict(base, mem_avail_mb=200)),
                        ("no slot of its kind", dict(base, slots_cap=0, slots_busy=0, ages=[])),
                        ("paused", dict(base, paused=1))):
            with self.subTest(name):
                shutil.rmtree(os.path.join(rd_common.STATE_DIR, "down"), True)
                p, _, _ = self.plan({"a": json.dumps(a), "b": "unreachable"})
                ha = next(h for h in p.hosts if h.name == "a")
                self.assertIsNone(ha.eta)
                self.assertEqual((sorted(h.name for h in p.hosts), p.away), (["a", "b"], []))
        shutil.rmtree(os.path.join(rd_common.STATE_DIR, "down"), True)
        p, _, _ = self.plan({"a": json.dumps(base), "b": "unreachable"})   # queued, cold: a real eta
        self.assertIsNotNone(p.hosts[0].eta)
        self.assertEqual(([h.name for h in p.hosts], [h.name for h in p.away]), (["a"], ["b"]))


class ProbeSnippet(unittest.TestCase):
    """The PROBE perl, run locally against a fake ~/rr (RR_OS=linux + RR_PROC/RR_SYS fixtures)."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="probe-", dir=rdmods.TEST_HOME)
        self.addCleanup(shutil.rmtree, self.d, True)
        self.root = os.path.join(self.d, "rr")
        proc, sysd = os.path.join(self.d, "proc"), os.path.join(self.d, "sys", "class", "thermal")
        for p in (proc, os.path.join(sysd, "thermal_zone0"), os.path.join(sysd, "thermal_zone1"),
                  os.path.join(self.root, "slots")):
            os.makedirs(p)
        test_run.wfile(os.path.join(proc, "meminfo"), "MemTotal: 8000000 kB\nMemAvailable: 2000000 kB\n")
        test_run.wfile(os.path.join(proc, "loadavg"), "3.50 1 1 1/1 1\n")
        test_run.wfile(os.path.join(proc, "cpuinfo"), "processor\t: 0\n\nprocessor\t: 1\n")
        test_run.wfile(os.path.join(sysd, "thermal_zone0", "temp"), "41000\n")
        test_run.wfile(os.path.join(sysd, "thermal_zone1", "temp"), "63500\n")
        self.env = rdmods.child_env(self.d, RR_ROOT=self.root, RR_OS="linux", RR_PROC=proc,
                                    RR_SYS=os.path.join(self.d, "sys"))

    def run_probe(self, req):
        p = subprocess.run(["/usr/bin/perl", "-e", rd_pool.PROBE], input=json.dumps(req), env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_the_probe_offers_one_heavy_slot_less_while_an_agent_browser_is_open(self):
        run = os.path.join(self.d, "run")
        self.env.update(RR_BROWSER_RUN=run)
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: 67108864 kB\nMemAvailable: 60000000 kB\n")
        req = {"slots": 10, "heavy_slots": 5}
        self.assertEqual(int(self.run_probe(req)["heavy_cap"]), 5)
        test_run.wfile(os.path.join(run, "chrome-devtools-mcp-abc", "server.sock"), "")
        self.assertEqual(int(self.run_probe(req)["heavy_cap"]), 4)

    def test_a_browser_job_waits_only_for_browser_jobs_until_they_hold_half_of_the_slots(self):
        me = str(os.getpid())
        test_run.wfile(os.path.join(self.root, "wait", me), "1.0\n")
        job = {"cls": "browser"}

        def before(job):
            return rd_pool.runs_before(types.SimpleNamespace(entry=None, guess=None, probe=self.run_probe({"slots": 2})), job)
        self.assertEqual((before(job), before({"cls": "normal"}), before({"cls": "normal", "priority": 1})), (0, 1, 0))
        test_run.wfile(os.path.join(self.root, "wait", me), "1.0 browser\n")
        self.assertEqual(before(job), 1)
        test_run.wfile(os.path.join(self.root, "wait", me), "1.0\n")
        test_run.wfile(os.path.join(self.root, "slots", "0.own"), "label=ab\tkind=browser\tcmd=true\n")
        with open(os.path.join(self.root, "slots", "0"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            self.assertEqual(before(job), 1)
        self.assertEqual(rd_pool.runs_before(types.SimpleNamespace(entry=None, guess=None, probe={"waiting": 3}), job), 3)   # an older runner there

    def test_where_short_jobs_go_first_a_job_waits_only_for_those_before_it(self):
        wait = lambda ago, rest: "%.3f%s\n" % (time.time() - ago, rest)  # noqa: E731
        kids = [subprocess.Popen(["sleep", "30"]) for _ in range(3)]
        for k, text in zip(kids, (wait(0, " guess=1000.0"), wait(3000, " guess=1000.0"), wait(0, ""))):
            self.addCleanup(k.wait)
            self.addCleanup(k.kill)
            test_run.wfile(os.path.join(self.root, "wait", str(k.pid)), text)
        host = rd_pool.Host("w", {}, {"short_first": True})
        host.probe = self.run_probe({"slots": 2})
        for guess, want in ((50.0, 0), (110.0, 1), (130.0, 2), (1100.0, 3)):      # ahead: 1000 - 900, unknown = 120, 1000
            host.guess = (guess, guess)
            self.assertEqual(rd_pool.runs_before(host, {"cls": "normal"}), want, guess)
        host.entry = {}
        self.assertEqual(rd_pool.runs_before(host, {"cls": "normal"}), 3)          # the oldest first: all of them

    def test_spare_growth_stamp(self):
        """slots/.spare_last (rr_runner.pl spare_gate): its age and busy count, read by the runner's own
        spare_stamp (the share-spec block); missing, garbage, a symlink or a future mtime = no fields.
        Round-1 fix: read with the occupancy under a shared slots/.spare_lock, never waited for - no lock
        file = no stamp yet; the lock busy (a spare admission right now) = no refill budget (0, 0)."""
        self.assertNotIn("spare_age_s", self.run_probe({"slots": 4}))
        f = os.path.join(self.root, "slots", ".spare_last")
        test_run.wfile(f, "3\n")
        t = time.time() - 20
        os.utime(f, (t, t))
        self.assertNotIn("spare_busy", self.run_probe({"slots": 4}))        # no .spare_lock: no stamp
        lk = os.path.join(self.root, "slots", ".spare_lock")
        test_run.wfile(lk, "")
        o = self.run_probe({"slots": 4})
        self.assertEqual(o["spare_busy"], 3)
        self.assertTrue(19 <= o["spare_age_s"] <= 22, o)
        with open(lk, "a") as h:
            fcntl.flock(h, fcntl.LOCK_EX)                                   # a runner mid spare admission
            o = self.run_probe({"slots": 4})
        self.assertEqual((o["spare_busy"], o["spare_age_s"]), (0, 0))
        os.utime(f, (time.time() + 600,) * 2)
        self.assertNotIn("spare_busy", self.run_probe({"slots": 4}))
        test_run.wfile(f, "x\n")
        self.assertNotIn("spare_busy", self.run_probe({"slots": 4}))
        os.unlink(f)
        os.symlink(os.path.join(self.d, "other"), f)
        test_run.wfile(os.path.join(self.d, "other"), "3\n")
        self.assertNotIn("spare_busy", self.run_probe({"slots": 4}))
        os.unlink(f)
        os.mkfifo(f)                                         # a FIFO never blocks the probe: no fields
        self.assertNotIn("spare_busy", self.run_probe({"slots": 4}))

    def test_cont_is_rd_measures_curve(self):
        """ev.cont (the probe's Perl) equals rd-measure's per-level curve on the same runs.log: one definition,
        pinned. Without q.cont (rr_cont_aware 0) there is none."""
        os.makedirs(os.path.join(self.root, "log"))
        test_run.wfile(os.path.join(self.root, "log", "runs.log"), test_measure.overlap_fixture())
        t0 = test_measure.T0
        req = {"slots": 4, "kinds": [list(k) for k in rd_pool.KINDS], "kind": "other", "now": t0 + 40000, "days": 30,
               "cont": [rd_pool.CONT_RUN_MIN_S, rd_pool.CONT_KEY_MIN, rd_pool.CONT_ROWS]}
        got = {int(k): v for k, v in self.run_probe(req)["ev"]["cont"].items()}
        want = test_measure.m.contention(test_measure.rows(test_measure.overlap_fixture()), t0, t0 + 40000)["hp"]["curve"]
        self.assertEqual(sorted(got), sorted(want))
        for n in want:
            self.assertEqual(got[n][0], want[n][0])
            self.assertAlmostEqual(got[n][1], want[n][1])
        self.assertEqual(sorted(want), sorted(test_measure.WANT_CURVE))
        del req["cont"]
        self.assertNotIn("cont", self.run_probe(req)["ev"])

    def test_slots_cap_fails_closed_and_rr_proc_needs_the_harness(self):
        """Round-3: slots.cap is read by the share-spec slots_cap_read, the runner's own rule - one number caps
        the slots, a planted symlink is ignored, anything else (too long, garbage) = 0: nothing admitted. And
        the probe honours RR_PROC only with RR_TEST=1 (the fake says load 3.50)."""
        cap = os.path.join(self.root, "slots.cap")
        self.assertEqual(self.run_probe({"slots": 4})["slots_cap"], 4)
        for text, want in (("2\n", 2), ("garbage\n", 0), ("1" * 65 + "\n", 0), ("3 x\n", 0)):
            test_run.wfile(cap, text)
            self.assertEqual(self.run_probe({"slots": 4})["slots_cap"], want, text)
        os.unlink(cap)
        os.mkfifo(cap)                                                       # never hangs, admits nothing
        self.assertEqual(self.run_probe({"slots": 4})["slots_cap"], 0)
        os.unlink(cap)
        os.symlink(os.path.join(self.d, "elsewhere"), cap)
        self.assertEqual(self.run_probe({"slots": 4})["slots_cap"], 4)
        self.assertEqual(float(self.run_probe({"slots": 4})["load1"]), 3.5)
        self.env = dict(self.env, RR_TEST="")
        self.assertNotEqual(self.run_probe({"slots": 4}).get("load1"), "3.50")

    def test_planted_fifos_never_hang_the_probe(self):
        """Round-2 fix: every file the probe reads goes through the share-spec small_read (non-blocking, no
        symlink, regular files only, bounded): FIFOs at a held slot's .who / .own, at a slot lock and at
        speed - with .spare_lock held by the probe meanwhile - are just unreadable."""
        slots = os.path.join(self.root, "slots")
        test_run.wfile(os.path.join(slots, ".spare_lock"), "")
        fh = open(os.path.join(slots, "0"), "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        self.addCleanup(fh.close)
        for f in ("0.who", "0.own", "1", os.path.join("..", "speed")):       # (a FIFO slots.cap: its own test)
            os.mkfifo(os.path.join(slots, f))
        o = self.run_probe({"slots": 4})                    # (run_probe's own 30 s timeout = a hang)
        self.assertEqual((o["slots_busy"], o["jobs"]), (1, []))
        self.assertNotIn("speed", o)

    def test_readings_slots_cap_speed_and_warmth(self):
        held = []
        for name in ("0", "heavy-0"):
            fh = open(os.path.join(self.root, "slots", name), "a")
            fcntl.flock(fh, fcntl.LOCK_EX)
            held.append(fh)
        self.addCleanup(lambda: [h.close() for h in held])
        repo = os.path.join(self.d, "repo")
        os.makedirs(os.path.join(repo, "server"))
        test_run.wfile(os.path.join(repo, "server", "package.json"), "{}")
        test_run.wfile(os.path.join(repo, "server", "package-lock.json"), "{\"v\": 1}")
        shas = rd_pool.deps_shas(repo, ["server", "nolock"])
        self.assertEqual([s[0] for s in shas], ["server"])
        req = {"slots": 4, "heavy_slots": 2, "slug": "app.1234abcd", "deps": shas}
        # a 32 GB worker: its RAM holds 3 heavy jobs, so the fleet's 2 is the cap
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: 33554432 kB\nMemAvailable: 8388608 kB\n")
        o = self.run_probe(req)
        self.assertEqual((float(o["load1"]), int(o["ncpu"]), o["mem_free_pct"], o["mem_avail_mb"], o["mem_total_mb"]),
                         (3.5, 2, 25, 8192, 32768))
        self.assertEqual(o["temp"], 63.5)
        self.assertEqual((int(o["slots_cap"]), o["slots_busy"], int(o["heavy_cap"]), o["heavy_busy"], o["heavy_ram_cap"]),
                         (4, 1, 2, 1, 2))
        self.assertEqual((o["warm_git"], o["warm_deps"]), (0, 0))
        self.assertNotIn("speed", o)
        # rd-tune's cap, a benchmarked speed, the bare repo and a store entry with this lockfile
        test_run.wfile(os.path.join(self.root, "slots.cap"), "1\n")
        test_run.wfile(os.path.join(self.root, "speed"), "0.75\n")
        os.makedirs(os.path.join(self.root, "git", "app.1234abcd.git"))
        nm = os.path.join(self.root, "deps", "k1", "node_modules")
        os.makedirs(nm)
        test_run.wfile(os.path.join(nm, ".rr-deps-stamp"), "%s v22.0.0 ci --no-audit" % shas[0][1])
        o = self.run_probe(req)
        self.assertEqual((int(o["slots_cap"]), o["slots_busy"], o["speed"]), (1, 1, 0.75))
        self.assertEqual((o["warm_git"], o["warm_deps"]), (1, 1))
        # a mirror of the same repo with these packages also counts as warm
        shutil.rmtree(os.path.join(self.root, "deps"))
        mnm = os.path.join(self.root, "w", "app.1234abcd-0123456789ab", "server", "node_modules")
        os.makedirs(mnm)
        test_run.wfile(os.path.join(mnm, ".rr-deps-stamp"), "%s v22" % shas[0][1])
        self.assertEqual(self.run_probe(req)["warm_deps"], 1)
        self.assertEqual(self.run_probe(dict(req, slug="../x"))["warm_git"], 0)   # never a path

    def node_bin(self, out):
        """RR_PATH with a `node` that prints `out` for `node -v` (None: no node at all)."""
        b = tempfile.mkdtemp(dir=self.d)
        if out is not None:
            test_run.wfile(os.path.join(b, "node"), "#!/bin/sh\nprintf '%s'\n" % out)
            os.chmod(os.path.join(b, "node"), 0o755)
        self.env = dict(self.env, RR_PATH=b)

    def test_setup_lanes_follow_the_runners_full_stamp(self):
        """setup_lanes: per q.wt mirror id, the runner's own deps() decision on its FULL stamp (digest, the
        worker's raw `node -v`, the install args): ready = the mirror holds it; npm clone = only the store
        entry deps/<deps_key> does; cold otherwise - a stamp of another Node version, or packages only in
        another worktree's mirror, is not there (no store clone can take them). warm_deps / warm_wt are lane
        0's; no q.wt: neither setup_lanes nor a change to the digest guesses."""
        import hashlib
        repo = os.path.join(self.d, "repo")
        for rel in ("", "server"):
            test_run.wfile(os.path.join(repo, rel, "package.json"), "{}")
            test_run.wfile(os.path.join(repo, rel, "package-lock.json"), "{\"v\": %d}" % len(rel))
        shas = rd_pool.deps_shas(repo, ["", "server"])
        self.assertEqual([r[2] for r in shas], ["npm", "npm"])
        slug, ids = "app.1234abcd", ["0123456789ab", "aaaaaaaaaaaa"]
        req = {"slots": 2, "slug": slug, "deps": shas, "wt": ids}
        self.node_bin("v22.9.0\n")
        full = {rel: "%s v22.9.0\n ci --no-audit --no-fund" % sha for rel, sha, _ in shas}

        def plant(top, rel, text):
            test_run.wfile(os.path.join(self.root, top, rel, "node_modules", ".rr-deps-stamp"), text)

        def store(rel, text, spare=""):
            key = hashlib.sha256(("%s\0%s\0%s" % (slug, rel, full[rel])).encode()).hexdigest()[:32]
            plant(os.path.join("deps", spare + key), "", text)

        def got(r=req):
            o = self.run_probe(r)
            return o.get("setup_lanes"), o.get("setup_fresh"), o["warm_deps"], o.get("warm_wt")
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        # another worktree's mirror holds the exact packages: the runner cannot clone from it
        for rel in full:
            plant(os.path.join("w2", slug + "-ffffffffffff"), rel, full[rel])
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        # this mirror holds them, but from Node 20: not this stamp
        for rel, sha, _ in shas:
            plant(os.path.join("w2", slug + "-" + ids[0]), rel, "%s v20.1.0\n ci --no-audit --no-fund" % sha)
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        # the store holds ./server's only: still an install for ./
        store("server", full["server"])
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        store("", full[""])
        self.assertEqual(got(), (["clone", "clone"], "clone", 1, 0))
        # a ready copy of each entry a mirror lacks: a rename, not a copy; one missing = still a clone
        store("server", full["server"], ".ready-")
        self.assertEqual(got(), (["clone", "clone"], "clone", 1, 0))
        store("", full[""], ".ready-")
        self.assertEqual(got(), (["spare", "spare"], "spare", 1, 0))
        for e in os.listdir(os.path.join(self.root, "deps")):
            if e.startswith(".ready-"):
                shutil.rmtree(os.path.join(self.root, "deps", e))
        # this mirror holds ./ exactly: ./server is still a clone
        plant(os.path.join("w2", slug + "-" + ids[0]), "", full[""])
        self.assertEqual(got(), (["clone", "clone"], "clone", 1, 0))
        plant(os.path.join("w2", slug + "-" + ids[0]), "server", full["server"])
        self.assertEqual(got(), (["ready", "clone"], "clone", 1, 1))
        # npm remembered --legacy-peer-deps for this repo: the runner's stamp carries it, so no entry matches
        test_run.wfile(os.path.join(self.root, "state", slug + ".legacy-peer-deps"), "1\n")
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        os.unlink(os.path.join(self.root, "state", slug + ".legacy-peer-deps"))
        # no node on the run's PATH: the runner's version is "" and so is the probe's
        self.node_bin(None)
        self.assertEqual(got(), (["cold", "cold"], "cold", 0, 0))
        plant(os.path.join("w2", slug + "-" + ids[1]), "", "%s  ci --no-audit --no-fund" % shas[0][1])
        plant(os.path.join("w2", slug + "-" + ids[1]), "server", "%s  ci --no-audit --no-fund" % shas[1][1])
        self.assertEqual(got()[0], ["cold", "ready"])
        # `node -v` not answering: no exact state (the digest guesses), and the probe still answers in time
        b = tempfile.mkdtemp(dir=self.d)
        test_run.wfile(os.path.join(b, "node"), "#!/bin/sh\nexec /bin/sleep 20\n")
        os.chmod(os.path.join(b, "node"), 0o755)
        self.env = dict(self.env, RR_PATH=b)
        t = time.monotonic()
        o = self.run_probe(req)
        self.assertLess(time.monotonic() - t, 3.0)
        self.assertNotIn("setup_lanes", o)
        self.assertEqual(o["warm_wt"], 1)                          # lane 0's digest-prefix guess, as before
        plant(os.path.join("w2", slug + "-" + ids[0]), "server", "%s v20 ci" % ("0" * 64))
        self.assertEqual(self.run_probe(req)["warm_wt"], 0)
        # a node that closes its output and lingers (a wrapper's child): still bounded, nothing on stderr
        test_run.wfile(os.path.join(b, "node"), "#!/bin/sh\nprintf 'v1\\n'\nexec >&-\n/bin/sleep 20 &\nexec /bin/sleep 20\n")
        t = time.monotonic()
        p = subprocess.run(["/usr/bin/perl", "-e", rd_pool.PROBE], input=json.dumps(req), env=self.env,
                           capture_output=True, text=True, timeout=30)
        self.assertLess(time.monotonic() - t, 3.0)
        self.assertEqual((p.returncode, p.stderr), (0, ""))
        self.assertNotIn("setup_lanes", json.loads(p.stdout))
        self.node_bin("v22.9.0\n")
        o = self.run_probe(dict(req, deps=[]))                    # no lockfile: nothing to install anywhere
        self.assertEqual((o["setup_lanes"], o["warm_deps"], o["warm_wt"]), (["ready", "ready"], 1, 1))
        # no mirror ids, or entries without their tool (an older client): the digest guesses, no setup_lanes
        o = self.run_probe(dict(req, wt=[]))
        self.assertNotIn("setup_lanes", o)
        self.assertEqual((o["warm_deps"], "warm_wt" in o), (1, False))
        self.assertNotIn("setup_lanes", self.run_probe(dict(req, wt=["../../x"])))     # never a path
        self.assertNotIn("setup_lanes", self.run_probe(dict(req, deps=[r[:2] for r in shas])))

    def test_a_deps_dir_with_a_non_ascii_name(self):
        """The deps dir is a UTF-8 byte path on the worker (rr_runner.pl to_bytes): the probe answers, and
        the store key it checks is the runner's."""
        import hashlib
        repo = os.path.join(self.d, "urepo")
        for rel in ("caf\u00e9", "\u65e5\u672c"):
            test_run.wfile(os.path.join(repo, rel, "package.json"), "{}")
            test_run.wfile(os.path.join(repo, rel, "package-lock.json"), "{}")
        shas = rd_pool.deps_shas(repo, ["caf\u00e9", "\u65e5\u672c"])
        slug = "u.1"
        self.node_bin("v22.9.0\n")
        for rel, sha, _ in shas:
            stamp = "%s v22.9.0\n ci --no-audit --no-fund" % sha
            key = hashlib.sha256(("%s\0%s\0%s" % (slug, rel, stamp)).encode()).hexdigest()[:32]
            test_run.wfile(os.path.join(self.root, "deps", key, "node_modules", ".rr-deps-stamp"), stamp)
        o = self.run_probe({"slots": 2, "slug": slug, "deps": shas, "wt": ["0123456789ab"]})
        self.assertEqual((o["setup_lanes"], o["warm_deps"]), (["clone"], 1))

    def test_pnpm_is_ready_only_on_its_full_stamp_and_never_a_clone(self):
        """pnpm (rr_runner.pl pnpm_deps): the stamp adds every other install input (package.json files
        below, patches/, pnpm-workspace.yaml) and the pnpm version; it is there or it is an install -
        pnpm has no store clone, so another mirror's packages are cold."""
        repo = os.path.join(self.d, "prepo")
        test_run.wfile(os.path.join(repo, "package.json"), '{"packageManager": "pnpm@9.1.2+sha512.ab"}')
        test_run.wfile(os.path.join(repo, "pnpm-lock.yaml"), "lockfileVersion: 9\n")
        test_run.wfile(os.path.join(repo, "pnpm-workspace.yaml"), "packages: [pkgs/*]\n")
        test_run.wfile(os.path.join(repo, "pkgs", "a", "package.json"), '{"name": "a"}')
        test_run.wfile(os.path.join(repo, "dist", "package.json"), "{}")          # ignored: not in the mirror
        test_run.wfile(os.path.join(repo, ".pnpmfile.cjs"), "x")                  # ignored too
        test_run.wfile(os.path.join(repo, ".gitignore"), "dist/\n.pnpmfile.cjs\n")
        os.makedirs(os.path.join(repo, "pkgs", "b"))
        os.symlink(os.path.join(repo, "pkgs", "a", "package.json"), os.path.join(repo, "pkgs", "b", "package.json"))
        # (an untracked symlink: the overlay never ships it)
        git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(git + ["add", "package.json", "pnpm-lock.yaml", ".gitignore"], check=True)
        subprocess.run(git + ["commit", "-qm", "init"], check=True)        # the rest: untracked or changed
        test_run.wfile(os.path.join(repo, "package.json"), '{"packageManager": "pnpm@9.1.2+sha512.ab"} ')
        row = rd_pool.deps_shas(repo, [""])[0]
        self.assertEqual(row[2:3] + row[4:], ["pnpm", "9.1.2"])
        h = hashlib_sha256_files(repo, ["package.json", "pkgs/a/package.json", "pnpm-workspace.yaml"])
        self.assertEqual(row[3], h)
        slug, wt = "p.1", "0123456789ab"
        req = {"slots": 2, "slug": slug, "deps": [row], "wt": [wt]}
        self.node_bin("v22.9.0\n")
        full = "%s %s v22.9.0\n pnpm@9.1.2 install --frozen-lockfile" % (row[1], row[3])
        mine = os.path.join(self.root, "w2", "%s-%s" % (slug, wt), "node_modules", ".rr-deps-stamp")
        test_run.wfile(os.path.join(self.root, "w2", slug + "-ffffffffffff", "node_modules", ".rr-deps-stamp"), full)
        o = self.run_probe(req)
        self.assertEqual((o["setup_lanes"], o["warm_deps"], o["warm_wt"]), (["cold"], 0, 0))
        test_run.wfile(mine, "%s %s v22.9.0\n pnpm@9.1.2 install --frozen-lockfile" % (row[1], "0" * 64))
        self.assertEqual(self.run_probe(req)["setup_lanes"], ["cold"])         # a workspace package.json changed
        test_run.wfile(mine, full)
        o = self.run_probe(req)
        self.assertEqual((o["setup_lanes"], o["warm_deps"], o["warm_wt"]), (["ready"], 1, 1))
        # what the mirror gets is HEAD's checkout + the overlay: a committed file dropped from the index but
        # kept here (now ignored) is still in the checkout; an ignored file never committed is not
        test_run.wfile(os.path.join(repo, ".gitignore"), "dist/\n")
        subprocess.run(git + ["add", "-A"], check=True, capture_output=True)
        subprocess.run(git + ["commit", "-qm", "x"], check=True, capture_output=True)
        subprocess.run(git + ["rm", "-q", "--cached", ".pnpmfile.cjs"], check=True, capture_output=True)
        test_run.wfile(os.path.join(repo, ".gitignore"), "dist/\n.pnpmfile.cjs\n")
        got = rd_pool.deps_shas(repo, [""])[0][3]
        self.assertEqual(got, hashlib_sha256_files(repo, [".pnpmfile.cjs", "package.json", "pkgs/a/package.json",
                                                          "pkgs/b/package.json", "pnpm-workspace.yaml"]))

    def test_the_probe_uses_the_runners_own_rules(self):
        """The probe's stamp parts come from rr_runner.pl itself (node_dir, PNPM_DEFAULT) and must match
        its npm args; a runner refactor that breaks the extraction fails here, not silently in placement."""
        self.assertIn("use constant NODE_DIR_OK => 1;", rd_pool.PROBE)
        self.assertNotIn("print STDERR", rd_pool.node_dir_pl())
        self.assertRegex(rd_pool.pnpm_default() or "", r"^\d+\.\d+\.\d+$")
        with open(os.path.join(os.path.dirname(rd_pool.__file__), "rr_runner.pl")) as f:
            src = f.read()
        self.assertIn("my @args = ('ci', '--no-audit', '--no-fund', @{ $h{stamps}{npm_args} }, "
                      "(-e $legacy ? '--legacy-peer-deps' : ()));", src)
        self.assertIn('my $stamp = sha_files($lock, "$dir/package.json", "$dir/.npmrc") . " $nodev @args";', src)
        self.assertIn('" $nodev pnpm\\@$ver install --frozen-lockfile";', src)
        self.assertIn('sub deps_key { substr(Digest::SHA::sha256_hex("$h{repo_slug}\\0$_[0]\\0$_[1]"), 0, 32) }', src)
        with open(os.path.join(os.path.dirname(rd_pool.__file__), "rd_run.py")) as f:
            self.assertIn('"stamps": {"dirs": deps, "npm_args": []}', f.read())


# nickmbp's measured slowdown at 1..7 jobs (research section 5: 1.9x at 5, 3.8x at 7)
CURVE7 = {str(n): [30, x] for n, x in zip(range(1, 8), (1.0, 1.0, 1.2, 1.5, 1.9, 2.6, 3.8))}


class ContentionAware(unittest.TestCase):
    """Learned concurrency: slowdown() / knee() / apply_curve() and score()'s one contention factor."""
    JOB = rd_pool.classify(["npx", "vitest", "run"])

    def host(self, name="a", busy=0, cont=None, sig=100.0, load=0.0, ncpu=16, **cfg):
        h = rd_pool.Host(name, dict({"rr_slots": 8, "rr_slots_base": 2}, **cfg), {"speed": 1.0})
        e = {"sig": [sig] * 5, "kind": [0, None], "pk": {}, "rows": []}
        if cont:
            e["cont"] = cont
        h.probe, h.rtt = dict(probe(slots_cap=8, slots_busy=busy, load=load, ncpu=ncpu, mem_mb=64000), ev=e), 0.0
        return h

    def score(self, h):
        rd_pool.score(h, self.JOB, rd_common.DEFAULTS)
        return h

    def test_curve_fit_and_knee(self):
        """Throughput n / slowdown on 1.0/1.0/1.2/1.5/1.9/2.6/3.8 is 1, 2, 2.5, 2.67, 2.63, 2.31, 1.84: base 3
        (4 jobs gain under 10 % over 3), top 5 (the largest within 90 % of the best). Past the data the
        slowdown is proportional; a dip is lifted (more jobs never faster); a level under CONT_MIN runs is no
        evidence; no curve = 1.0."""
        pts = rd_pool.cont_points(CURVE7)
        self.assertEqual(rd_pool.knee(lambda n: rd_pool.curve_slowdown(pts, n), 8), (3, 5))
        self.assertAlmostEqual(rd_pool.curve_slowdown(pts, 8), 3.8 * 8 / 7)
        self.assertAlmostEqual(rd_pool.curve_slowdown(rd_pool.cont_points({"1": [30, 1.0], "3": [30, 2.0]}), 2), 1.5)
        self.assertEqual(rd_pool.cont_points({"1": [30, 1.2], "2": [40, 1.0], "3": [29, 9.0]}), [(1, 1.2), (2, 1.2)])
        self.assertEqual(rd_pool.curve_slowdown([], 7), 1.0)
        self.assertEqual(rd_pool.knee(lambda n: 1.0, 1), (1, 1))

    def test_learned_base_and_ceiling_reach_the_slot_rule(self):
        h = self.score(self.host(cont=CURVE7))
        self.assertEqual((h.cfg["rr_slots_base"], h.cfg["rr_conc_max"]), (3, 5))
        self.assertEqual(rd_pool.slot_cap(h), 5)
        self.assertEqual(rd_pool.slot_rule(h)[:2], (3, 5))
        h = self.score(self.host(cont=CURVE7, busy=5))
        self.assertEqual((h.free, h.state), (0, "busy"))                 # at its ceiling: queued, not free
        for h in (self.score(self.host()), self.score(self.host(cont=CURVE7, rr_cont_aware=0))):
            self.assertEqual(h.cfg["rr_slots_base"], 2)                  # no curve / switch off: today's base...
            self.assertNotIn("rr_conc_max", h.cfg)                       # ...and today's cap
            self.assertEqual(rd_pool.slot_cap(h), 8)
        h = self.host(cont={"1": [30, 1.0], "2": [30, 3.0]}, rr_slots=4)   # base never under 2, top never over max_slots
        rd_pool.apply_curve(h)
        self.assertEqual((h.cfg["rr_slots_base"], h.cfg["rr_conc_max"]), (2, 1))
        h = self.host(cont={"1": [30, 1.0]}, rr_slots=4)
        rd_pool.apply_curve(h)
        self.assertEqual((h.cfg["rr_slots_base"], h.cfg["rr_conc_max"]), (2, 4))

    def test_a_few_odd_runs_at_one_level_do_not_lower_the_ceiling(self):
        """trialvm's real curve: 11 runs that were quick by chance while 5 jobs ran, beside hundreds showing that 10
        jobs at once run at the usual speed. The worker keeps all its slots."""
        h = self.host(cont={"5": [11, 0.28], "6": [15, 0.84], "7": [18, 0.74], "8": [59, 1.0], "9": [53, 1.005],
                            "10": [441, 1.0]}, rr_slots=10)
        rd_pool.apply_curve(h)
        self.assertEqual((h.cfg["rr_slots_base"], h.cfg["rr_conc_max"]), (10, 10))

    def test_score_prices_the_concurrency_the_job_joins(self):
        """A worker at 4 of its 5 with the curve runs this job at 5 jobs (1.9x): an empty slower worker that
        finishes sooner ranks first; when the loaded one still wins, it ranks first."""
        for b_sig, first in ((150.0, "b"), (250.0, "a")):
            a = self.score(self.host("a", busy=4, cont=CURVE7, sig=100.0))
            b = self.score(self.host("b", sig=b_sig))
            self.assertEqual((a.state, b.state), ("free", "free"))
            self.assertAlmostEqual(a.run_s, 190.0)
            self.assertEqual(min((a, b), key=lambda h: h.eta).name, first)

    def test_one_factor_the_worst_source_never_a_product(self):
        """f is the larger of the curve and the load evidence, never their product: overloaded (2.0 per CPU: no
        spare room, so 2 held of base 3) joining at 3 jobs (1.2x) runs at 2.0 / cpu_share (the overload
        factor), not 1.2 x that; at 5 jobs on an idle worker the curve's 1.9 wins over cpu_share's 1.0."""
        h = self.score(self.host(busy=2, cont=CURVE7, load=32.0, ncpu=16))
        share = rd_pool.cpu_share(32.0, 16, self.JOB["cls"])
        self.assertTrue(h.overloaded)
        self.assertAlmostEqual(rd_pool.slowdown(h, 3), 1.2)
        self.assertAlmostEqual(h.run_s, 100.0 * 2.0 / share)
        self.assertAlmostEqual(self.score(self.host(busy=4, cont=CURVE7)).run_s, 190.0)
        # a learned ceiling of 1 that leaves no free slot keeps the load term (the older run had a free slot)
        one = {str(n): [30, x] for n, x in zip(range(1, 8), (1.0, 2.5, 3.8, 5.0, 6.2, 7.5, 8.8))}
        on, old = (self.score(self.host(busy=1, cont=one, load=32.0, ncpu=16, rr_cont_aware=a)) for a in (1, 0))
        self.assertEqual((on.state, old.overloaded), ("busy", True))
        self.assertGreaterEqual(on.run_s, old.run_s)
        low = [self.host(load=7.2, ncpu=8, busy=2, rr_overload_ratio=0.8, rr_cont_aware=a, rr_slots_base=2)
               for a in (1, 0)]                                        # a threshold under 1 never lowers it
        on, old = (self.score(h) for h in low)
        self.assertGreaterEqual(on.run_s, old.run_s)
        for load in (32.0, 96.0):                                      # no curve: never below the older hold-off
            on, old = (self.score(self.host(load=load, ncpu=8, rr_cont_aware=a)) for a in (1, 0))
            self.assertTrue(on.overloaded)
            self.assertAlmostEqual(on.run_s, old.run_s)
        off = self.score(self.host(busy=1, cont=CURVE7, load=32.0, ncpu=16, rr_cont_aware=0))   # base 2: 1 free
        self.assertTrue(off.overloaded)
        self.assertAlmostEqual(off.run_s, 100.0 / share * 2.0)            # the switch: the constant-base formula exactly


class HpCap(unittest.TestCase):
    """hp's fleet cap: fleet.json's max_slots / heavy_slots (read here, not pinned: the steward tunes them) ride in every request header (host_for: pool, --host and
    warm plans alike), win over a lower rd-tune slots.cap, and the placement's queue estimate counts them. The
    contention cap is hp's learned ceiling now (rd_pool.apply_curve: conc_max), so max_slots is only the
    fleet ceiling. Its heavy_slots is only a ceiling too: hp's live RAM decides (24 GB -> 2, 32 GB -> 3, 48 GB -> 5),
    never above that ceiling."""
    setUp, run_probe = ProbeSnippet.setUp, ProbeSnippet.run_probe     # same fake ~/rr + /proc

    def hp(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(rd_pool.__file__)), "fleet.json")) as f:
            return next(m for m in json.load(f)["machines"] if m["name"] == "hp")

    def test_the_fleet_cap_reaches_the_worker_and_beats_its_slots_cap(self):
        hp = self.hp()
        slots, ceiling = hp["max_slots"], hp["heavy_slots"]
        self.assertTrue(1 <= ceiling <= slots, (slots, ceiling))
        h = rd_pool.host_for(dict(rd_common.DEFAULTS), hp)
        self.assertEqual(h.cfg["rr_slots"], slots)
        test_run.wfile(os.path.join(self.root, "slots.cap"), "10\n")      # a higher rd-tune cap never raises it
        # 24 GB (as Linux reads it: a little under), 32 GB, 48 GB; never above the fleet ceiling
        for kb, heavy in ((24411000, 2), (25165824, 2), (32800000, 3), (33554432, 3), (50331648, 5)):
            test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: %d kB\nMemAvailable: 16777216 kB\n" % kb)
            o = self.run_probe({"slots": h.cfg["rr_slots"], "heavy_slots": hp["heavy_slots"]})
            self.assertEqual((int(o["slots_cap"]), int(o["heavy_cap"])), (slots, min(heavy, ceiling)), kb)
        # the job's need_gb rides in the request: the probe's cap is the runner's (32 GB, a 12 GB job: 2)
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: 33554432 kB\nMemAvailable: 16777216 kB\n")
        o = self.run_probe({"slots": 6, "heavy_slots": 6, "need_gb": 12})
        self.assertEqual((int(o["heavy_cap"]), o["heavy_ram_cap"]), (2, 2))
        # no readable total: the fleet mem_gb, else at most 1 - never the bare ceiling 6
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "")
        self.assertEqual(int(self.run_probe({"slots": 6, "heavy_slots": 6, "mem_gb": 24})["heavy_cap"]), 2)
        self.assertEqual(int(self.run_probe({"slots": 6, "heavy_slots": 6})["heavy_cap"]), 1)
        # the planner sends both (rd_pool.heavy_fields)
        self.assertEqual(rd_pool.heavy_fields(h), {"heavy_slots": ceiling, "mem_gb": 32})

    def test_placement_and_queue_estimate_use_the_fleet_slots(self):
        hp = self.hp()
        n = hp["max_slots"]
        pu = PlanUnit("setUp")
        pu.setUp()
        self.addCleanup(pu.doCleanups)

        def hp_probe(busy):
            return dict(probe(slots_cap=n, slots_busy=busy, heavy_cap=3, ncpu=8, mem_mb=16000),
                        held=[[i, 30] for i in range(busy)], ages=[30] * busy, waiting=0)
        machines = [hp, worker("b", 0.3)]
        p, m = pu.plan(machines, {"rd-hp": hp_probe(n - 1), "b": probe(slots_busy=2)})
        reqs = {c.args[0].name: c.args[1] for c in m.call_args_list}
        self.assertEqual((reqs["hp"]["slots"], reqs["hp"]["heavy_slots"]), (n, hp["heavy_slots"]))   # the header the runner caps on
        self.assertEqual((reqs["hp"]["mem_gb"], reqs["hp"]["need_gb"]), (32, 2))     # its RAM fallback, the job's need
        h = next(x for x in p.hosts if x.name == "hp")
        self.assertEqual((h.state, h.queue_s), ("free", 0.0))                         # all but one held: one open
        p, _ = pu.plan(machines, {"rd-hp": hp_probe(n), "b": probe(slots_busy=2)})
        h = next(x for x in p.hosts if x.name == "hp")
        self.assertEqual(h.state, "busy")                                             # every slot held: it queues
        self.assertGreater(h.queue_s, 0.0)


class ProbeShareSwitch(unittest.TestCase):
    """The PROBE's share switch: RR_SHARE_FILE / ~/rr/share; Colima stop on a Mac worker."""
    setUp, run_probe = ProbeSnippet.setUp, ProbeSnippet.run_probe     # same fake ~/rr + /proc

    def test_levels_scale_slots_and_missing_file_is_max(self):
        req = {"slots": 8, "heavy_slots": 6, "slug": "", "deps": []}
        # a 64 GB worker (nickmbp's size): its RAM holds 7 heavy jobs, the fleet's 6 is the cap; the old words
        # give the old counts
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\n")
        o = self.run_probe(req)
        self.assertEqual((o["share"], int(o["slots_cap"]), int(o["heavy_cap"])), ("max", 8, 6))
        self.assertNotIn("ram_cap_mb", o)                                            # no switch: no cap
        share = os.path.join(self.d, "share-file")
        self.env["RR_SHARE_FILE"] = share
        for text, want in (("some\n", ("medium", 6, 4)), ("max", ("high", 8, 6)), ("off\n", ("off", 8, 6)),
                           ("bogus", ("off", 8, 6)), ("low", ("low", 2, 1)), ("cpu=75 ram=8", ("custom", 4, 1))):
            test_run.wfile(share, text)
            o = self.run_probe(req)
            self.assertEqual((o["share"], int(o["slots_cap"]), int(o["heavy_cap"])), want, text)
        test_run.wfile(share, "some")
        o = self.run_probe({"slots": 1, "heavy_slots": 1})
        self.assertEqual((int(o["slots_cap"]), int(o["heavy_cap"])), (1, 1))         # floor, min 1
        self.assertEqual((o["share_cpu"], o["ram_cap_mb"]), (75, 32768))
        # an 8 GB worker: the preset RAM cap bites (medium = 4 GB: 2 jobs, no heavy one)
        test_run.wfile(os.path.join(self.d, "proc", "meminfo"), "MemTotal: 8388608 kB\nMemAvailable: 4194304 kB\n")
        o = self.run_probe(req)
        self.assertEqual((int(o["slots_cap"]), int(o["heavy_cap"]), o["ram_cap_mb"]), (2, 0, 4096))
        # no RR_SHARE_FILE on Linux: ~/rr/share
        del self.env["RR_SHARE_FILE"]
        test_run.wfile(os.path.join(self.root, "share"), "off")
        self.assertEqual(self.run_probe(req)["share"], "off")

    def test_a_mac_opens_spare_slots_faster_unless_the_gap_is_already_shorter(self):
        gap = lambda os_, **cfg: rd_pool.host_for(cfg, {"name": "m", "os": os_}).cfg.get("rr_spare_gap_s")  # noqa: E731
        self.assertEqual(gap("mac", rr_spare_gap_s=60), 10)
        self.assertEqual(gap("mac", rr_spare_gap_s=0), 0)
        self.assertEqual(gap("linux", rr_spare_gap_s=60), 60)

    def test_mac_load_is_its_busy_cores_while_the_cpu_has_idle_time(self):
        head = "      cpu    load average\n us sy id   1m   5m   15m\n  1  1 98  27.0 26.0 23.0\n"
        self.env.update(RR_OS="darwin", RR_SYSCTL_hw_ncpu="18", RR_SYSCTL_hw_memsize=str(64 << 30))

        def load(loadavg, sample):
            self.env.update(RR_SYSCTL_vm_loadavg="{ %s 26.00 23.00 }" % loadavg, RR_SYSCTL_cpu_sample=sample)
            return self.run_probe({"slots": 8})["load1"]
        self.assertAlmostEqual(load("27.00", head + " 41 14 45  27.0 26.0 23.0\n"), 9.9)
        self.assertEqual(load("40.00", head + " 90 10  0  40.0 26.0 23.0\n"), 40)     # really full
        self.assertEqual(load("40.00", ""), 40)                                       # no sample: the average
        self.assertEqual(load("6.00", head + " 1 1 98  6.0 26.0 23.0\n"), 6)          # under one per core

    def test_mac_reports_its_memory_room_and_the_pressure_pause(self):
        share = os.path.join(self.d, "share-file")
        test_run.wfile(share, "cpu=100 ram=4")
        self.env.update(RR_SHARE_FILE=share, RR_OS="darwin", RR_SYSCTL_hw_memsize=str(16 << 30),
                        RR_SYSCTL_hw_ncpu="10", RR_SYSCTL_kern_memorystatus_level="60", RR_USED_MB="1000")
        o = self.run_probe({"slots": 4, "heavy_slots": 1})
        self.assertEqual((o["share"], o["ram_cap_mb"], o["mem_room_mb"]), ("custom", 4096, 3096))   # cap - used
        self.assertNotIn("paused", o)
        self.env["RR_USED_MB"] = "0"
        test_run.wfile(share, "high")                                   # 12 GB cap: free memory - floor is less
        o = self.run_probe({"slots": 4})
        self.assertEqual(o["mem_room_mb"], 9830 - 3276)
        self.env["RR_SYSCTL_kern_memorystatus_vm_pressure_level"] = "4"
        self.assertEqual(self.run_probe({"slots": 4})["paused"], "pressure")
        test_run.wfile(share, "off")
        o = self.run_probe({"slots": 4})
        self.assertEqual(o["share"], "off")
        self.assertNotIn("paused", o)                                   # off says it all

    def fake_colima(self):
        log = os.path.join(self.d, "colima.log")
        c = os.path.join(self.d, "fakecolima")
        test_run.wfile(c, '#!/bin/sh\necho "colima $*" >> %s\n' % log)
        os.chmod(c, 0o755)
        os.makedirs(os.path.join(self.root, "state"))
        test_run.wfile(os.path.join(self.root, "state", "colima.started"), "")
        self.env.update(RR_COLIMA=c, RR_SHARE_FILE=os.path.join(self.d, "share-file"),
                        RR_COLIMA_SOCK=os.path.join(self.d, "no-sock"))
        test_run.wfile(self.env["RR_SHARE_FILE"], "off")
        return log

    def wait_gone(self, path):
        end = time.time() + 10
        while os.path.exists(path) and time.time() < end:
            time.sleep(0.05)
        self.assertFalse(os.path.exists(path), path)

    def test_share_off_idle_mac_stops_colima_in_the_background(self):
        log = self.fake_colima()
        mark = os.path.join(self.root, "state", "colima.started")
        self.run_probe({"slots": 2})                                   # RR_OS=linux: never
        time.sleep(0.3)
        self.assertFalse(os.path.exists(log))
        self.env["RR_OS"] = "darwin"
        held = open(os.path.join(self.root, "slots", "5"), "a")        # any held slot counts
        fcntl.flock(held, fcntl.LOCK_EX)
        self.run_probe({"slots": 2})
        time.sleep(0.3)
        self.assertFalse(os.path.exists(log))
        held.close()
        test_run.wfile(self.env["RR_SHARE_FILE"], "some")
        self.run_probe({"slots": 2})                                   # sharing: keep it
        time.sleep(0.3)
        self.assertFalse(os.path.exists(log))
        test_run.wfile(self.env["RR_SHARE_FILE"], "off")
        o = self.run_probe({"slots": 2})
        self.assertEqual(o.get("docker"), "stopping")
        self.wait_gone(mark)
        self.wait_gone(os.path.join(self.root, "colima.lock"))
        with open(log) as f:
            self.assertEqual(f.read(), "colima stop\n")
        o = self.run_probe({"slots": 2})                               # stopped: nothing more to do
        self.assertNotIn("docker", o)


class PoolE2E(test_run.RunBase):
    """Real rrun against two workers (w1 fast, w2 slow), each with its own HOME."""

    def setUp(self):
        super().setUp()
        self.whome = {}
        for n in ("w1", "w2"):
            self.whome[n] = os.path.join(self.d, "home-" + n)
            os.makedirs(self.whome[n])
        self.fleet = os.path.join(self.d, "fleet.json")
        self.set_fleet()
        # fixed worker readings (the probe and the runner's memory gate read these, not this Mac)
        self.proc = os.path.join(self.d, "proc")
        os.makedirs(self.proc)
        test_run.wfile(os.path.join(self.proc, "meminfo"), "MemTotal: 32000000 kB\nMemAvailable: 24000000 kB\n")
        test_run.wfile(os.path.join(self.proc, "loadavg"), "0.10 0 0 1/1 1\n")
        test_run.wfile(os.path.join(self.proc, "cpuinfo"), "processor\t: 0\n\nprocessor\t: 1\n")

    def set_fleet(self, w1_slots=2, w2_slots=2, **cfg):
        write_fleet(self.fleet, [worker("w1", 1.0, max_slots=w1_slots), worker("w2", 0.5, max_slots=w2_slots)])
        self.write_cfg(fleet_path=self.fleet, **cfg)

    def env(self, **extra):
        homes = ",".join("%s=%s" % kv for kv in sorted(getattr(self, "whome", {}).items()))
        base = {"FAKE_SSH_HOMES": homes, "RRUN_RECONNECT_WAIT": "0"}
        if getattr(self, "proc", None):
            base.update(RR_OS="linux", RR_PROC=self.proc)
        return super().env(**dict(base, **extra))

    def target(self):
        st = json.loads(self.read(rd_common.RRUN_STATE.replace(rdmods.TEST_HOME, self.home)))
        return st["last"]["target"]

    def hold_slot(self, worker, name="0"):
        d = os.path.join(self.whome[worker], "rr", "slots")
        os.makedirs(d, exist_ok=True)
        fh = open(os.path.join(d, name), "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        self.addCleanup(fh.close)

    def test_runs_on_the_fastest_free_worker(self):
        r = self.rrun("/bin/sh", "-c", "echo hi")
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertEqual(self.target(), "w1")
        self.assertTrue(os.path.isdir(os.path.join(self.whome["w1"], "rr", "w2")))
        self.assertFalse(os.path.exists(os.path.join(self.whome["w2"], "rr", "w2")))
        self.assertIn("slots_busy", self.read(self.sshlog))     # probed

    def test_unreachable_before_go_moves_to_the_next_worker(self):
        r = self.rrun("/bin/sh", "-c", "echo hi", FAKE_SSH_RUNDOWN_HOSTS="w1")
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertIn("w1 unreachable", r.stderr)
        self.assertIn("- trying w2", r.stderr)
        self.assertEqual(self.target(), "w2")
        # ONE route.log line for the invocation (2026-11-13: a host line + a `none` line double-counted)
        self.assertEqual([ln.split()[2] for ln in self.route_lines()], ["w2"])

    def test_a_worker_that_stopped_hearing_us_before_go_means_the_next_worker(self):
        """2026-12-28: this Mac's link stalled for a minute, the runners gave up in their setup, and the jobs
        ended as infra 143 (some 130) though nothing had started."""
        for rc in (129, 130, 143):
            with self.subTest(rc=rc):
                r = self.rrun("/bin/sh", "-c", "echo hi", FAKE_SSH_QUIET_HOSTS="w1", FAKE_SSH_QUIET_RC=str(rc))
                self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
                self.assertIn("w1 stopped hearing from this Mac before the command started - trying w2", r.stderr)
                self.assertEqual(self.target(), "w2")
                shutil.rmtree(os.path.join(self.whome["w2"], "rr"))      # w1 is the first choice again

    def test_every_worker_stopped_hearing_us_never_runs_a_strict_job_here(self):
        r = self.rrun("/bin/sh", "-c", "echo hi", RRUN_STRICT="1", FAKE_SSH_QUIET_HOSTS="w1,w2", FAKE_SSH_QUIET_RC="143")
        self.assertEqual((r.returncode, r.stdout), (75, ""), r.stderr)

    def test_pool_down_runs_here_loudly_but_never_a_db_job_or_strict(self):
        """Owner (2026-11-13): "if the compute's failing then it should just run locally, but really it
        should not like to do that." Every worker unreachable: a normal job runs here with one loud line
        and route.log `fallback-local`; a DB job never (75: it must never meet a real DB here), nor
        RRUN_STRICT=1 (75)."""
        down = dict(FAKE_SSH_RUNDOWN_HOSTS="w1,w2", RRUN_RECONNECT_WAIT="0")
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', **down)
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)
        self.assertRegex(r.stderr, r"\nrrun: pool unavailable \(w2 unreachable .*\), ran LOCALLY on this Mac\n$")
        self.assertEqual([ln.split()[2] for ln in self.route_lines()], ["fallback-local"])
        r = self.rrun("/bin/sh", "-c", "echo ran", RRUN_STRICT="1", **down)
        self.assertEqual((r.returncode, r.stdout), (75, ""), r.stderr)
        self.assertNotIn("LOCALLY", r.stderr)
        marker = os.path.join(self.d, "db-ran")
        r = self.rrun("/bin/sh", "-c", "touch %s; : test:db" % marker, **down)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("a db job never runs on this machine", r.stderr)
        self.assertNotIn("LOCALLY", r.stderr)
        self.assertFalse(os.path.exists(marker))
        self.assertEqual([ln.split()[2] for ln in self.route_lines()][-2:], ["mini", "none"])

    def refused_then_reopened(self, **down):
        """rrun of a job that w1 looks open for, refuses, and takes 3 s later; w2 cannot be reached (down)."""
        self.set_fleet(rr_wait_min=0.25)
        looks_open = os.path.join(self.d, "home-looks-open")
        os.makedirs(looks_open)
        cap = os.path.join(self.whome["w1"], "rr", "slots.cap")
        os.makedirs(os.path.dirname(cap), exist_ok=True)
        test_run.wfile(cap, "0\n")
        reopen = __import__("threading").Timer(3, lambda: test_run.wfile(cap, "2\n"))
        reopen.start()
        try:
            r = self.rrun("/bin/sh", "-c", "echo hi", RRUN_STRICT="1", FAKE_SSH_PROBE_HOMES="w1=" + looks_open,
                          timeout=120, **down)
        finally:
            reopen.cancel()
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertIn("w1 is not taking jobs for now", r.stderr)
        self.assertEqual(self.target(), "w1")
        return r

    def test_a_worker_lost_after_a_busy_one_means_wait_not_pool_down(self):
        """With hp down, a job every live worker refused for the moment failed to connect to hp last and
        ended 75 ("pool unavailable") though the live workers were only busy."""
        r = self.refused_then_reopened(FAKE_SSH_RUNDOWN_HOSTS="w2")
        self.assertIn("w2 unreachable", r.stderr)

    def test_a_dead_worker_is_not_tried_after_a_refusal(self):
        r = self.refused_then_reopened(FAKE_SSH_DOWN_HOSTS="w2")
        self.assertNotIn("w2", r.stderr)
        r = self.rrun("--jobs", FAKE_SSH_DOWN_HOSTS="w2")
        self.assertRegex(r.stdout + r.stderr, r"not answering[^\n]*w2")

    def test_optional_worker_down_is_silent_and_skipped_next_time(self):
        write_fleet(self.fleet, [worker("w1", 1.0), dict(worker("w2", 0.5), optional=True)])
        for k in range(2):
            open(self.sshlog, "w").close()
            r = self.rrun("/bin/sh", "-c", "echo hi", FAKE_SSH_DOWN_HOSTS="w2")
            self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
            self.assertNotIn("w2", r.stderr)                     # no note, no warning about it
            self.assertEqual(self.target(), "w1")
            probed_w2 = any("'w2'" in ln and "slots_busy" in ln for ln in self.read(self.sshlog).splitlines())
            self.assertEqual(probed_w2, k == 0)                  # the second job skips it (down memo)
        r = self.rrun("--where", "true", FAKE_SSH_DOWN_HOSTS="w2")
        self.assertRegex(r.stdout, r"\nw2 +w2 +down +\(ssh: connect to host w2 port 22: Operation timed out; "
                                   r"jobs skip it for 120s; optional: not tried\)\n")      # probed afresh
        r = self.rrun("--jobs", FAKE_SSH_DOWN_HOSTS="w2")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("away (optional workers): w2", r.stdout)
        self.assertNotIn("not answering", r.stdout)

    def slug(self):
        return rd_run.resolve_worktree(self.wt)["slug"]

    def hold_known(self, worker, secs, name="0"):
        """Hold a slot on `worker` the way a runner does (slots/<i> flock + .who + .own), with a holder
        command whose runs.log median there is `secs`: the probe's queue estimate sees a real holder."""
        d = os.path.join(self.whome[worker], "rr", "slots")
        os.makedirs(d, exist_ok=True)
        fh = open(os.path.join(d, name), "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        self.addCleanup(fh.close)
        now = int(time.time())
        test_run.wfile(os.path.join(d, name + ".who"), "%s %d %d abcdef012345\n" % (self.slug(), now, os.getpid()))
        test_run.wfile(os.path.join(d, name + ".own"), "id=t\tstart=%d\tpid=%d\tcmd=holder-%d\n"
                       % (now, os.getpid(), secs))
        logd = os.path.join(self.whome[worker], "rr", "log")
        os.makedirs(logd, exist_ok=True)
        t = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(now - 60))
        with open(os.path.join(logd, "runs.log"), "a") as f:
            for _ in range(3):
                f.write("%s repo=%s wt=b sha=c outcome=rc=0 prepare_s=0.2 cmd_s=%d argv=holder-%d\n"
                        % (t, self.slug(), secs, secs))
        return fh

    def route_lines(self):
        p = os.path.join(self.home, ".local", "state", "rdocker", "route.log")
        return [ln for ln in self.read(p).splitlines() if " rrun " in ln] if os.path.exists(p) else []

    def test_lost_race_waits_there_no_bounce(self):
        """The probe saw w1 free (another client then took the slot): the job queues on w1 - it says so
        - and runs there when the slot frees, never a 73 bounce to w2 (2026-11-13: 68 bounces a day)."""
        self.set_fleet(w1_slots=1, w2_slots=1, rr_move_max=0)
        os.makedirs(os.path.join(self.whome["w1"], "rr", "slots"), exist_ok=True)
        fh = open(os.path.join(self.whome["w1"], "rr", "slots", "0"), "a")
        fcntl.flock(fh, fcntl.LOCK_EX)
        empty = os.path.join(self.d, "probe-home")
        os.makedirs(empty)
        p = self.popen("/bin/sh", "-c", "echo hi", FAKE_SSH_PROBE_HOMES="w1=" + empty)
        time.sleep(4)
        fh.close()
        out, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, out), (0, "hi\n"), err)
        self.assertIn("rrun: queued on w1: a slot should free soon (it looked free when planned) (next in line)", err)
        self.assertNotIn("trying w2", err)
        self.assertNotIn("no free slot", err)
        self.assertEqual(self.target(), "w1")
        self.assertEqual(len(self.route_lines()), 1, self.route_lines())

    def test_waits_on_the_best_busy_worker_with_a_visible_line(self):
        """w1 (2x w2's speed) is busy, its holder ends in ~20 s: finishing there beats the free w2,
        so the job queues on w1 with an estimate, and runs there once the slot frees."""
        self.set_fleet(w1_slots=1, w2_slots=1, rr_move_max=0)
        fh = self.hold_known("w1", 20)
        r = self.rrun("--where", "/bin/sh", "-c", "echo hi")
        self.assertRegex(r.stdout, r"\nw1 +w1 +busy +0/1 .* +\d+s +\d+s-\d+s +\(default\) .*\n")   # queue, run-rank
        self.assertRegex(r.stdout, r"pick: w1 \(earliest finish ~\d+s: queues there about \d+s, then runs")
        p = self.popen("/bin/sh", "-c", "echo hi")
        time.sleep(3)
        fh.close()
        out, err = p.communicate(timeout=60)
        self.assertEqual((p.returncode, out), (0, "hi\n"), err)
        self.assertRegex(err, r"rrun: queued on w1: about \d+ s \(next in line\); 1 of 1 slots busy")
        self.assertEqual(self.target(), "w1")

    def test_moves_at_most_once(self):
        """Both workers busy with long holders: the job queues on w1. w2 frees -> it moves there once
        (runs.log on w1: moved). w2 is taken again and then w1 frees: no second move; it waits on w2."""
        self.set_fleet(w1_slots=1, w2_slots=1, rr_move_poll_s=0.3)
        f1 = self.hold_known("w1", 600)
        f2 = self.hold_known("w2", 900)
        p = self.popen("/bin/sh", "-c", "echo hi")
        err = []

        def read():
            for ln in p.stderr:
                err.append(ln)
        t = threading.Thread(target=read, daemon=True)
        t.start()
        end = time.time() + 20
        while time.time() < end and not any("queued on w1" in ln for ln in err):
            time.sleep(0.1)
        self.assertTrue(any("queued on w1" in ln for ln in err), err)
        time.sleep(1.5)
        f2.close()                                                   # w2 frees: clearly better now
        while time.time() < end and not any("moving to w2" in ln for ln in err):
            time.sleep(0.05)
        f2 = self.hold_known("w2", 900)                              # ...and is taken again at once
        self.assertTrue(any("moving to w2" in ln for ln in err), err)
        while time.time() < end and not any("queued on w2" in ln for ln in err):
            time.sleep(0.1)
        f1.close()                                                   # w1 frees: it may not move back
        time.sleep(2)
        f2.close()
        out, _ = p.communicate(timeout=60)
        t.join(5)
        text = "".join(err)
        self.assertEqual((p.returncode, out), (0, "hi\n"), text)
        self.assertEqual(text.count("moving to"), 1, text)
        self.assertIn(" ahead); move 1 of 2", text)
        self.assertEqual(self.target(), "w2")
        runs = self.read(os.path.join(self.whome["w1"], "rr", "log", "runs.log"))
        self.assertIn("outcome=moved", runs)
        self.assertRegex(runs, r"(?m) guess=[\d.]+/[\d.]+$")        # the second estimate, from this plan's probe
        # one route.log line; push_s is the push alone, the wait on w1 is retry_s
        (ln,), = [self.route_lines()]
        st = dict(kv.split("=", 1) for kv in ln.split("\t")[1].split())
        self.assertGreater(float(st["retry_s"]), 1.0, ln)
        self.assertLess(float(st["push_s"]), 5, ln)

    def test_lost_after_go_repeatable_job_runs_once_more_elsewhere(self):
        self.set_fleet(rr_reattach_backoff_s=[0, 0, 0], rr_detach_grace_s=60)     # every reattach to w1 drops too
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, "vitest", FAKE_SSH_DROP_HOSTS="w1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rrun: w1 went away mid-run (lost connection); re-running once on w2", r.stderr)
        self.assertEqual(self.read(marker), "x\nx\n")
        self.assertEqual(self.target(), "w2")

    def test_db_job_reruns_once_only_when_the_worker_went_away(self):
        """Each rrun DB job gets its own throwaway database on the worker, so a lost connection (the
        exit code never arrived) re-runs it once elsewhere; a real exit code never re-runs."""
        self.set_fleet(rr_reattach_backoff_s=[0, 0, 0], rr_detach_grace_s=60)     # every reattach drops too
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, "test:db", FAKE_SSH_DROP_HOSTS="w1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("rrun: w1 went away mid-run (lost connection); re-running once on w2", r.stderr)
        self.assertEqual(self.read(marker), "x\nx\n")
        self.assertEqual(self.target(), "w2")
        # a failing DB test is a failure, not a retry
        os.unlink(marker)
        r = self.rrun("/bin/sh", "-c", "echo x >> %s; exit 3" % marker, "test:db")
        self.assertEqual((r.returncode, self.read(marker)), (3, "x\n"), r.stderr)
        self.assertNotIn("re-running", r.stderr)
        # ... also when the link drops right after the exit code got through (during cleanup)
        os.unlink(marker)
        r = self.rrun("/bin/sh", "-c", "echo x >> %s; exit 3" % marker, "test:db",
                      FAKE_SSH_DROP_HOSTS="w1", FAKE_SSH_KEEP_EXIT="1")
        self.assertEqual((r.returncode, self.read(marker)), (3, "x\n"), r.stderr)
        self.assertIn("dropped after the command finished there (exit 3)", r.stderr)
        # lost twice: once more only, then 76 (infra: it may have run)
        os.unlink(marker)
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, "test:db", FAKE_SSH_DROP_HOSTS="w1,w2")
        self.assertEqual((r.returncode, self.read(marker)), (76, "x\nx\n"), r.stderr)
        self.assertIn("rrun: infra (exit 76", r.stderr)
        self.assertIn("it may have run there, so it is not re-run automatically", r.stderr)
        # a job not known to be repeatable (an arbitrary script) still never re-runs
        os.unlink(marker)
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, FAKE_SSH_DROP_HOSTS="w1")
        self.assertEqual((r.returncode, self.read(marker)), (76, "x\n"), r.stderr)

    def test_heavy_and_db_jobs_never_fall_back_to_this_machine_in_a_pool(self):
        marker = os.path.join(self.d, "ran")
        for name in ("tsc", "test:db"):
            with self.subTest(job=name):
                r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, name, FAKE_SSH_DOWN_HOSTS="w1,w2")
                self.assertEqual(r.returncode, 75, r.stderr)
                self.assertIn("rrun: infra (exit 75", r.stderr)
                self.assertIn("job never runs on this machine", r.stderr)
                self.assertFalse(os.path.exists(marker))
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', FAKE_SSH_DOWN_HOSTS="w1,w2")
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)   # normal job: local

    def test_light_job_runs_here_when_every_worker_stays_busy(self):
        self.set_fleet(w1_slots=1, w2_slots=1, rr_local_after_s=1, rr_local_min_free_gb=0)
        self.hold_slot("w1")
        self.hold_slot("w2")
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', "lint")
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)
        self.assertIn("every worker stayed busy for 1 s", r.stderr)
        self.assertEqual(self.target(), "local")

    def test_where_shows_ready_where_the_runner_keeps_this_worktrees_mirror(self):
        """The mirror id rrun probes for is the one the runner names this worktree's mirror with: after
        a real run made the mirror on w1, its packages planted there (the runner's full stamp) read "ready"
        on w1, and the same packages only in w2's store entry for that stamp read "clone"."""
        r = self.rrun("/bin/sh", "-c", "echo hi")              # no lockfile yet: no install on w1
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        made = [n for n in os.listdir(os.path.join(self.whome["w1"], "rr", "w2")) if not n.startswith(".")]
        self.assertEqual(len(made), 1, made)                    # the runner's own <repo_slug>-<id> mirror
        test_run.wfile(os.path.join(self.wt, "package.json"), "{}")
        test_run.wfile(os.path.join(self.wt, "package-lock.json"), "{}")
        import hashlib
        sha = rd_pool.deps_shas(self.wt, [""])[0][1]
        node = shutil.which("node", path=self.env()["RR_PATH"])     # the runner's `node -v` there
        nv = subprocess.run([node, "-v"], capture_output=True, text=True).stdout if node else ""
        stamp = "%s %s ci --no-audit --no-fund" % (sha, nv)
        key = hashlib.sha256(("%s\0\0%s" % (made[0].rsplit("-", 1)[0], stamp)).encode()).hexdigest()[:32]
        for top in (os.path.join(self.whome["w1"], "rr", "w2", made[0]),
                    os.path.join(self.whome["w2"], "rr", "deps", key)):
            test_run.wfile(os.path.join(top, "node_modules", ".rr-deps-stamp"), stamp)
        r = self.rrun("--where", "npx", "tsc", "--noEmit")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"\nw1 +w1 .* ready +\d+s ")
        self.assertRegex(r.stdout, r"\nw2 +w2 .* clone +\d+s ")

    def test_where_host_and_single_worker(self):
        r = self.rrun("--where", "npx", "tsc", "--noEmit")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("job class: heavy", r.stdout)
        self.assertRegex(r.stdout, r"\nw1 +w1 +free")
        self.assertIn("pick: w1", r.stdout)
        self.assertFalse(os.path.exists(os.path.join(self.whome["w1"], "rr", "git")))   # nothing sent
        os.unlink(self.sshlog)
        r = self.rrun("--host", "w2", "/bin/sh", "-c", "echo hi")
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertEqual(self.target(), "w2")
        self.assertNotIn("slots_busy", self.read(self.sshlog))   # forced: no probe
        r = self.rrun("--host=nope", "true")
        self.assertEqual(r.returncode, 2)
        self.assertIn("no worker named 'nope'", r.stderr)
        # one enabled worker: no probe, its own name, the classic flow
        write_fleet(self.fleet, [worker("w1"), worker("w2", enabled=False)])
        os.unlink(self.sshlog)
        r = self.rrun("/bin/sh", "-c", "echo hi")
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertEqual(self.target(), "w1")
        self.assertNotIn("slots_busy", self.read(self.sshlog))

    def test_share_off_worker_is_skipped_and_a_forced_one_says_why(self):
        os.makedirs(os.path.join(self.whome["w1"], "rr"))
        test_run.wfile(os.path.join(self.whome["w1"], "rr", "share"), "off\n")
        kw = {"RR_SHARE_FILE": ""}                                      # Linux default: ~/rr/share
        r = self.rrun("/bin/sh", "-c", "echo hi", **kw)
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertEqual(self.target(), "w2")
        r = self.rrun("--where", "true", **kw)
        self.assertRegex(r.stdout, r"\nw1 +w1 +off ")
        r = self.rrun("--host", "w1", "/bin/sh", "-c", "echo hi", **kw)
        self.assertEqual((r.returncode, r.stdout), (73, ""), r.stderr)
        self.assertIn("w1 is not taking jobs (its owner turned sharing off)", r.stderr)
        # the probe saw w1 sharing, then the owner switched off: its runner refuses, the job moves on
        empty = os.path.join(self.d, "probe-home")
        os.makedirs(empty)
        # (a command w2 never ran: no evidence makes the faster bench speed, w1, the first try)
        r = self.rrun("/bin/sh", "-c", "echo hi", "fresh", FAKE_SSH_PROBE_HOMES="w1=" + empty, **kw)
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertIn("w1 is not taking jobs (its owner turned sharing off) - trying w2", r.stderr)

    def test_every_worker_drained_waits_and_takes_one_that_reopens(self):
        """A drain clears on its own (rd-tune frees the disk, the doctor reopens), unlike sharing turned off:
        when every worker refuses as drained, the job re-plans within its wait and runs on the one that
        reopened, instead of failing 73 at once."""
        self.set_fleet(rr_wait_min=0.25)
        caps = [os.path.join(self.whome[n], "rr", "slots.cap") for n in ("w1", "w2")]
        for c in caps:
            os.makedirs(os.path.dirname(c), exist_ok=True)
            test_run.wfile(c, "0\n")
        reopen = __import__("threading").Timer(3, lambda: test_run.wfile(caps[1], "2\n"))
        reopen.start()
        try:
            r = self.rrun("/bin/sh", "-c", "echo hi", timeout=120)
        finally:
            reopen.cancel()
        self.assertEqual((r.returncode, r.stdout), (0, "hi\n"), r.stderr)
        self.assertIn("not taking jobs for now (its doctor drained it", r.stderr)
        self.assertIn("re-planning", r.stderr)
        self.assertEqual(self.target(), "w2")

    def test_bench_writes_speed_on_each_worker(self):
        self.set_fleet(rr_bench_iters=2000)
        for n in self.whome:
            os.makedirs(os.path.join(self.whome[n], "rr"))
        r = self.rrun("--bench")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertRegex(r.stdout, r"w1 +[0-9.]+s  speed [0-9.]+\nw2 ")
        for n in self.whome:
            self.assertRegex(self.read(os.path.join(self.whome[n], "rr", "speed")), r"^[0-9.]+\n$")
        # a fresh worker (a new Mac) has no ~/rr yet: the bench makes it (private) and stores the speed
        shutil.rmtree(os.path.join(self.whome["w2"], "rr"))
        self.assertEqual(self.rrun("--bench", "--host", "w2").returncode, 0)
        self.assertRegex(self.read(os.path.join(self.whome["w2"], "rr", "speed")), r"^[0-9.]+\n$")
        self.assertEqual(os.stat(os.path.join(self.whome["w2"], "rr")).st_mode & 0o777, 0o700)
        r = self.rrun("--bench", FAKE_SSH_DOWN_HOSTS="w2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("w2         unreachable", r.stdout)

    # ---------------------------------------------------------------------------- Codex agents
    # rd_run.codex_quick (2026-11-14): a Codex agent's job takes a worker only when one is free NOW;
    # anything else runs here at once, as it would without rrun. A db job keeps every rule.
    CODEX = {"CODEX_SANDBOX": "seatbelt"}

    def test_codex_job_runs_on_a_free_worker(self):
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', **self.CODEX)
        self.assertEqual((r.returncode, r.stdout), (0, "mode=\n"), r.stderr)
        self.assertEqual(self.target(), "w1")

    def test_codex_job_never_queues_on_a_busy_pool(self):
        self.set_fleet(w1_slots=1, w2_slots=1)
        self.hold_slot("w1")
        self.hold_slot("w2")
        t0 = time.time()
        r = self.rrun("/bin/sh", "-c", 'echo "mode=$RDOCKER_MODE"', **self.CODEX)
        self.assertEqual((r.returncode, r.stdout), (0, "mode=local\n"), r.stderr)
        self.assertLess(time.time() - t0, 20)
        self.assertIn("no worker is free now (a Codex agent's job never waits for the pool) - running on the "
                      "laptop instead", r.stderr)
        self.assertEqual([ln.split()[2] for ln in self.route_lines()], ["local"])   # not a pool failure
        # negative control: anyone else's job queues there (gives up after rr_wait_min: 73, never ran)
        self.set_fleet(w1_slots=1, w2_slots=1, rr_wait_min=0.02)
        r = self.rrun("/bin/sh", "-c", "echo ran", timeout=90)
        self.assertEqual((r.returncode, r.stdout), (73, ""), r.stderr)

    def test_codex_heavy_job_runs_here_when_the_pool_is_down(self):
        marker = os.path.join(self.d, "ran")
        r = self.rrun("/bin/sh", "-c", "echo x >> %s" % marker, "tsc", FAKE_SSH_DOWN_HOSTS="w1,w2", **self.CODEX)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.read(marker), "x\n")
        self.assertIn("rrun: pool unavailable (every worker is down (a Codex agent's job never waits for the "
                      "pool)), ran LOCALLY on this Mac", r.stderr)
        self.assertEqual([ln.split()[2] for ln in self.route_lines()], ["fallback-local"])   # the steward sees it
        self.assertNotIn("receive-pack", self.read(self.sshlog))     # the probe said down: nothing was sent

    def test_codex_db_job_keeps_the_db_rule(self):
        marker = os.path.join(self.d, "db-ran")
        r = self.rrun("/bin/sh", "-c", "touch %s; : test:db" % marker, FAKE_SSH_DOWN_HOSTS="w1,w2", **self.CODEX)
        self.assertEqual(r.returncode, 75, r.stderr)
        self.assertIn("a db job never runs on this machine", r.stderr)
        self.assertFalse(os.path.exists(marker))



class Eligibility(PlanUnit):
    """Phase B (2026-11-11): fleet.json classes / cold_ok are hard - an ineligible worker is no
    candidate at all (not ranked, not a wait host, no shard, no hedge, no warm). max_cost_s is soft
    since 2026-11-13 (SlowWorker)."""

    def long_queue(self, slots=2):
        """A busy hp whose holders just started a 10-minute command: its queue is ~10 min."""
        now = time.time()
        return dict(probe(slots_busy=slots), ages=[5] * slots,
                    jobs=[{"cmd": "x", "start": now - 5, "med": 600} for _ in range(slots)])

    def ev(self, secs, n=3):
        return {"ev": {"sig": [secs] * n, "kind": [0, None], "pk": {}, "rows": []}}

    def test_class_not_taken_is_never_a_candidate_not_even_the_wait_host(self):
        tsc = rd_pool.classify(["npx", "tsc", "--noEmit"])
        lap = dict(worker("lap", 0.45), classes=["light", "normal", "db"])
        # lap is the only free worker, hp is full: a heavy job still never goes to lap
        p, _ = self.plan([lap, worker("hp", 1.5)], {"lap": probe(), "hp": probe(slots_busy=2)}, job=tsc)
        self.assertEqual(self.names(p), ["hp"])
        self.assertEqual([(h.name, why) for h, why in p.ineligible],
                         [("lap", "takes only light/normal/db jobs (this is heavy)")])
        # ... while a normal job may go there (when it finishes there first)
        p, _ = self.plan([lap, worker("hp", 1.5)], {"lap": probe(), "hp": self.long_queue()})
        self.assertEqual(self.names(p)[0], "lap")
        self.assertEqual(p.ineligible, [])
        # a down worker is still judged on its class (it is not even "down, try last")
        p, _ = self.plan([lap, worker("hp", 1.5)], {"hp": probe()}, job=tsc)
        self.assertEqual(self.names(p), ["hp"])

    def test_max_cost_uses_the_commands_own_history_at_the_workers_speed(self):
        full = rd_pool.classify(["npx", "vitest", "run"])
        named = rd_pool.classify(["npx", "vitest", "run", "src/a.test.ts"])
        mini = dict(worker("mini", 0.42), max_cost_s=120)
        ans = {"mini": dict(probe(), **self.ev(1500.0)), "hp": dict(probe(slots_busy=2), **self.ev(1500.0))}
        p, _ = self.plan([mini, worker("hp", 1.5)], ans, job=full)
        self.assertEqual(self.names(p), ["hp", "mini"])            # slow, not excluded: after hp
        self.assertEqual(p.ineligible, [])
        m = p.hosts[1]
        self.assertRegex(m.slow, r"^expected ~\d+m there, over its max_cost_s 120s$")
        ans = {"mini": dict(probe(), **self.ev(20.0)), "hp": dict(probe(slots_busy=2), **self.ev(20.0))}
        p, _ = self.plan([mini, worker("hp", 1.5)], ans, job=named)
        self.assertEqual(self.names(p)[0], "mini")                 # 20 s there: fine

    def test_cold_ok_false_refuses_a_job_whose_packages_are_not_there(self):
        mini = dict(worker("mini", 0.42), cold_ok=False)
        p, _ = self.plan([mini, worker("hp", 1.5)], {"mini": probe(warm_deps=0), "hp": probe(slots_busy=2)})
        self.assertEqual(self.names(p), ["hp"])
        self.assertIn("cold_ok: false", p.ineligible[0][1])
        p, _ = self.plan([mini, worker("hp", 1.5)], {"mini": probe(warm_deps=1), "hp": self.long_queue()})
        self.assertEqual(self.names(p)[0], "mini")

    def test_a_ready_only_worker_takes_only_jobs_whose_packages_are_loaded(self):
        """A copy from its store takes minutes on a 5400 rpm disk: such a job goes elsewhere."""
        for lanes, takes in ((["ready"], True), (["spare"], True), (["clone"], False), (["cold"], False)):
            with self.subTest(lanes=lanes):
                p, _ = self.plan([worker("mini", 0.42), worker("hp", 1.5)],
                                 {"mini": dict(probe(warm_deps=1), setup_lanes=lanes), "hp": self.long_queue()},
                                 top={"ready_hosts": ["mini"]})
                self.assertEqual("mini" in self.names(p), takes)
                if not takes:
                    self.assertIn("not loaded there", p.ineligible[0][1])

    def test_a_ready_only_worker_refuses_a_job_it_would_be_slow_at_even_when_it_is_the_only_free_one(self):
        """12-26: a whole client suite, expected 334 s there, was killed after 30 min on mini-b (limit 120 s)."""
        for limit, takes in ((1, False), (100000, True)):
            with self.subTest(limit=limit):
                p, _ = self.plan([dict(worker("mini", 0.42), max_cost_s=limit), worker("hp", 1.5)],
                                 {"mini": dict(probe(warm_deps=1), setup_lanes=["ready"]), "hp": self.long_queue()},
                                 top={"ready_hosts": ["mini"]})
                self.assertEqual("mini" in self.names(p), takes)
                if not takes:
                    self.assertIn("max_cost_s", p.ineligible[0][1])

    def test_a_ready_only_worker_is_judged_as_loaded_as_it_is_now(self):
        """80 s on the idle machine is within its 120 s, but not while other work already fills its disk and cores."""
        for load, takes in ((0.0, True), (12.0, False)):
            with self.subTest(load=load):
                mini = dict(probe(warm_deps=1, load=load), setup_lanes=["ready"], **self.ev(80.0))
                p, _ = self.plan([dict(worker("mini", 0.42), max_cost_s=120), worker("hp", 1.5)],
                                 {"mini": mini, "hp": self.long_queue()}, top={"ready_hosts": ["mini"]})
                self.assertEqual("mini" in self.names(p), takes)
                if not takes:
                    self.assertIn("max_cost_s", p.ineligible[0][1])

    def test_no_eligible_worker_at_all_says_why(self):
        tsc = rd_pool.classify(["npx", "tsc", "--noEmit"])
        ms = [dict(worker("a", 1.0), classes=["light"]), dict(worker("b", 0.5), classes=["db", "normal"])]
        p, _ = self.plan(ms, {"a": probe(), "b": probe()}, job=tsc)
        self.assertEqual(p.hosts, [])
        msg = rd_pool.no_eligible_msg(tsc, p.ineligible)
        self.assertIn("no eligible worker for this job (class heavy, predicted ~", msg)
        self.assertIn("a takes only light jobs (this is heavy); b takes only db/normal jobs", msg)
        lines = rd_pool.where_report(self.cfg, tsc, p)
        self.assertTrue(lines[-1].startswith("pick: none - no eligible worker"), lines)
        self.assertIn("never", "\n".join(lines))
        # unprobed (--host / one worker): the class rule still holds
        p, m = self.plan(ms, {"a": probe(), "b": probe()}, job=tsc, force="a")
        self.assertEqual((p.hosts, m.call_count), ([], 0))

    def test_no_shard_or_hedge_candidate_is_ever_ineligible(self):
        ms = [worker("w1", 1.0), worker("w2", 1.0), dict(worker("w3", 1.0), classes=["light"])]
        ans = {n: probe() for n in ("w1", "w2", "w3")}
        p, _ = self.plan(ms, ans)
        assign = rd_pool.shard_assign(self.cfg, p, rd_pool.classify(["npx", "vitest", "run"]))
        self.assertTrue(assign)
        self.assertNotIn("w3", [h.name for h in assign])
        self.assertNotIn("w3", self.names(p))

    def test_fleet_fields_validated(self):
        import rd_fleet
        self.assertEqual(set(rd_fleet.JOB_CLASSES), set(rd_pool.NEED_GB))
        good = dict(worker("w", 1.0), classes=["light", "normal"], max_cost_s=120, cold_ok=False,
                    history_since=1762800000)
        doc = {"version": 1, "client_keys": [], "machines": [good]}
        self.assertEqual(rd_fleet.problems(doc), [])
        for bad, want in (({"classes": []}, "classes must be"), ({"classes": ["fast"]}, "classes must be"),
                          ({"classes": ["light", "light"]}, "classes must be"), ({"classes": [1]}, "classes must be"),
                          ({"classes": "light"}, "wrong type"), ({"max_cost_s": 0}, "max_cost_s must be"),
                          ({"max_cost_s": "120"}, "wrong type"), ({"cold_ok": "no"}, "wrong type"),
                          ({"history_since": "1762800000"}, "wrong type"), ({"history_since": 12}, "history_since must be"),
                          ({"history_since": 9999999999}, "history_since must be")):
            with self.subTest(bad=bad):
                doc = {"version": 1, "client_keys": [], "machines": [dict(worker("w", 1.0), **bad)]}
                self.assertTrue([x for x in rd_fleet.problems(doc) if want in x], rd_fleet.problems(doc))

    def test_warm_visits_warm_only_and_slow_workers_too(self):
        """2026-11-11: a warm-only worker (cold_ok false) gets jobs only once its packages are there and
        a slow-disk one wins mostly then, so the warmer visits both; only a fleet share: off is skipped."""
        import rd_warm
        hs = [rd_pool.host_for(self.cfg, dict(worker("a", 1.0), cold_ok=False)),
              rd_pool.host_for(self.cfg, dict(worker("b", 1.0), shards=False)),
              rd_pool.host_for(self.cfg, dict(worker("c", 1.0)))]
        self.assertEqual([h.name for h in hs if rd_warm.warmable(h)], ["a", "b", "c"])
        hs[2].entry = dict(hs[2].entry, share="off")
        self.assertFalse(rd_warm.warmable(hs[2]))


class EligibilityE2E(test_run.RunBase):
    def test_no_eligible_worker_exits_77_at_once_and_runs_nothing(self):
        fleet = os.path.join(self.d, "fleet.json")
        write_fleet(fleet, [dict(worker("w1", 1.0), classes=["light"]), dict(worker("w2", 0.5), classes=["db"])])
        self.write_cfg(fleet_path=fleet)
        marker = os.path.join(self.d, "ran")
        t0 = time.time()
        r = self.rrun("/bin/sh", "-c", "echo x > %s; tsc" % marker, RRUN_RECONNECT_WAIT="0")
        self.assertEqual(r.returncode, 77, r.stderr)
        self.assertLess(time.time() - t0, 30)
        self.assertIn("rrun: needs-human (exit 77", r.stderr)
        self.assertIn("no eligible worker for this job (class heavy", r.stderr)
        self.assertIn("w1 takes only light jobs (this is heavy); w2 takes only db jobs", r.stderr)
        self.assertIn("tell the owner (fleet.json); rerunning will not help", r.stderr)
        self.assertFalse(os.path.exists(marker))
        self.assertNotIn("rrun-runner", self.read(self.sshlog))      # probes only, no runner session


for _n in [n for n in vars(PlanUnit) if n.startswith("test")]:
    setattr(Eligibility, _n, None)    # PlanUnit's fixture, not its tests


if __name__ == "__main__":
    unittest.main()
