"""Test access to the split rdocker modules (rd_common, rd_args, ... - see rdocker.py).

`r.X` reads X from the one module that defines it. Assigning through `r` raises: every module
reads its peers' names as `rd_common.X` at call time, so a patch only takes effect when it is set
on the defining module - use `owner("X")` (or the module itself) as the patch target.
"""
import atexit
import importlib
import os
import shutil
import sys
import tempfile
import types

# ---------------------------------------------------------------------------- hermetic test home
# Set BEFORE any rd_* import: rd_common computes every path from RDOCKER_HOME at import, so the
# whole suite (and every child it spawns, which inherits os.environ or uses child_env()) writes
# into a throwaway home, never the real ~/.config/rdocker or ~/.local/state/rdocker. A child that
# imports rdmods again reuses the parent's home (recognised by MARKER) instead of making its own.
# Guarded by tests/test_zz_hermetic.py.
MARKER = ".rdocker-test-home"
# Real binaries no test may reach: the ssh master / the mini, launchd, AppleScript, `open -a`,
# Tailscale, any real docker (~/.local/bin/docker is the LIVE shim -> the mini), and tmutil (the
# rrun runner excludes its root from Time Machine; a test must never touch the real TM settings), and pkill
# (rd-worker-mac's "Off now" signals the rd user's runners; a test must never signal a real process).
GUARDED = ("ssh", "osascript", "launchctl", "open", "colima", "tailscale", "Tailscale", "docker",
           "tmutil", "pkill")
STUB_EXIT = 97


def _test_home():
    h = os.environ.get("RDOCKER_HOME")
    if h and os.path.isfile(os.path.join(h, MARKER)):
        return h, False
    h = tempfile.mkdtemp(prefix="rdk-home-", dir="/tmp")   # short: unix socket paths cap at 104
    open(os.path.join(h, MARKER), "w").close()
    return h, True


TEST_HOME, _OWNED = _test_home()
STUB_BIN = os.path.join(TEST_HOME, "stub-bin")
STUB_LOG = os.path.join(TEST_HOME, "stub-calls.log")
if _OWNED:
    os.makedirs(STUB_BIN)
    for _name in GUARDED:
        _p = os.path.join(STUB_BIN, _name)
        with open(_p, "w") as _f:
            _f.write('#!/bin/sh\necho "$0 $*" >> "%s"\n'
                     'echo "rdocker tests: real $(basename "$0") is blocked" >&2\nexit %d\n'
                     % (STUB_LOG, STUB_EXIT))
        os.chmod(_p, 0o755)
    atexit.register(shutil.rmtree, TEST_HOME, True)
os.environ["RDOCKER_HOME"] = TEST_HOME
# A suite run from a Codex agent inherits CODEX_SANDBOX*, which switches rrun to its Codex rules
# (rd_run.codex_agent): only a test that sets them itself gets them.
for _k in [k for k in os.environ if k.startswith("CODEX_SANDBOX")]:
    del os.environ[_k]

# A test that writes the REAL ~/rr/git turns this Mac into a "worker" for the rrun-route hook, which
# then silently stops routing every agent's heavy commands here (2026-11-13: a push test did this for
# an hour). Fail the whole run loudly if any test creates it.
_REAL_RR_GIT = os.path.join(os.path.expanduser("~"), "rr", "git")
_RR_GIT_BEFORE = os.path.exists(_REAL_RR_GIT)


def _rr_git_leak_check():
    if not _RR_GIT_BEFORE and os.path.exists(_REAL_RR_GIT):
        sys.stderr.write("rdocker tests: LEAK - a test created %s (this disables rrun routing on this Mac); "
                         "remove it and give that test a temp HOME\n" % _REAL_RR_GIT)
        os._exit(3)


atexit.register(_rr_git_leak_check)
# rd_pool.is_self: the machine running the suite must never drop a test fleet's worker as "itself" (the
# Air is a worker in the real fleet.json). The self-exclusion tests set their own value.
os.environ["RR_SELF_IPS"] = ""
# rd_pool.self_share reads this Mac's own share switch in-process: never the real one (tests set their own)
os.environ["RR_SHARE_FILE"] = os.path.join(TEST_HOME, "no-share-file")
if not os.environ.get("PATH", "").startswith(STUB_BIN + ":"):
    os.environ["PATH"] = STUB_BIN + ":" + os.environ.get("PATH", "")


def safe_path(*dirs):
    """PATH for a child: the test's own stub dirs first, then the fail-closed GUARDED stubs, then
    the system dirs - so an unstubbed ssh/launchctl/osascript/docker can never fall through."""
    return ":".join(list(dirs) + [STUB_BIN, "/usr/bin", "/bin"])


def child_env(home, *bins, **extra):
    """Environment for a spawned rdocker under its own temp `home` (HOME and RDOCKER_HOME both
    point there). Drops caller RDOCKER_*/DOCKER_HOST/DOCKER_CONTEXT; PATH = safe_path(*bins)."""
    e = {k: v for k, v in os.environ.items()
         if not k.startswith("RDOCKER_") and k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}
    open(os.path.join(home, MARKER), "a").close()   # a child that imports rdmods keeps `home`
    e.update(HOME=home, RDOCKER_HOME=home, PATH=safe_path(*bins))
    # rr_runner.pl / the pool PROBE read the owner's share switch (/Users/Shared/rdocker/share on a
    # Mac) and manage a real /opt/homebrew/bin/colima: a test sees neither unless it asks for them.
    # RR_TEST=1: the runner and the PROBE honour their /proc fake (RR_PROC) only with it.
    e.update(RR_TEST="1")
    e.update(RR_SHARE_FILE=os.path.join(TEST_HOME, "no-share-file"),
             RR_COLIMA=os.path.join(TEST_HOME, "no-colima"),
             RD_LOCK=os.path.join(TEST_HOME, "no-rd-confined"))   # rd-tune: this Mac may be a locked worker
    # The share level's memory guard and RAM cap read this Mac's live memory pressure, free memory and
    # the test user's own processes (as a worker they are rd's): pinned here, so no test depends on how
    # busy the machine running the suite is. A test of the guard sets its own.
    e.update(RR_SYSCTL_kern_memorystatus_vm_pressure_level="1", RR_SYSCTL_kern_memorystatus_level="60",
             RR_USED_MB="0")
    # rd-worker-mac's menu status file, the owner's stop request and its pkill: never the real ones
    e.update(RD_STATUS_FILE=os.path.join(TEST_HOME, "no-status-file"), RD_STOP_REQ=os.path.join(TEST_HOME, "no-stop-req"),
             RD_SLOTS_DIR=os.path.join(TEST_HOME, "no-slots"), RD_PKILL=os.path.join(STUB_BIN, "pkill"),
             RD_TUNE=os.path.join(TEST_HOME, "no-rd-tune"))   # and its ~/rr prune: never the installed one
    e.update(extra)
    return e


STAGE = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
sys.path.insert(0, STAGE)
NAMES = ("rd_common", "rd_args", "rd_tunnel", "rd_route", "rd_janitor", "rd_daemon", "rd_cache", "rd_run", "rd_setup",
         "rd_reporter")
MODULES = [importlib.import_module(n) for n in NAMES]
# Tailscale is invoked by absolute path, not via PATH: point it at the stub too.
vars(MODULES[NAMES.index("rd_daemon")])["TS_CLI"] = os.path.join(STUB_BIN, "Tailscale")


def owner(name):
    """The module that defines `name` (stdlib modules they import resolve to the first importer)."""
    found = [m for m in MODULES if name in vars(m)]
    if not found:
        raise AttributeError("no rdocker module defines %r" % name)
    if len(found) > 1 and not isinstance(vars(found[0])[name], types.ModuleType):
        raise AttributeError("%r is bound in %s; expected one owner" % (name, [m.__name__ for m in found]))
    return found[0]


class _Reader:
    def __getattr__(self, name):
        return getattr(owner(name), name)

    def __setattr__(self, name, value):
        raise AttributeError("patch %s.%s, not r.%s" % (owner(name).__name__, name, name))


r = _Reader()
