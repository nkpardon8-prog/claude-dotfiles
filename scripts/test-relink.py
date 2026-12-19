#!/usr/bin/env python3
"""Tests for relink.py's "already linked" decision (no typing, no subprocesses: Popen is stubbed).

Run: python3 ~/.claude-dotfiles/scripts/test-relink.py
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
fails = 0


def check(label, cond):
    global fails
    print(("ok   " if cond else "FAIL ") + label)
    fails += 0 if cond else 1


def load(home, acct_uuid):
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"accountUuid": acct_uuid}}))
    os.environ["HOME"] = str(home)
    os.environ["RELINK_STATE"] = str(home / ".claude" / "relink-state.json")
    os.environ["RELINK_SESSIONS_DIR"] = str(home / ".claude" / "sessions")
    os.environ.pop("RELINK_CHILD", None)
    spec = importlib.util.spec_from_file_location("relink_under_test", HERE / "relink.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.Path.home = staticmethod(lambda: home)
    return m


def run_heal(m, sid):
    spawned = []
    m.subprocess.Popen = lambda *a, **k: spawned.append(a)
    sys.stdin = io.StringIO(json.dumps({"session_id": sid}))
    m.heal()
    return bool(spawned)


with tempfile.TemporaryDirectory() as t:
    home = Path(t)
    m = load(home, "acct-B")
    sess = home / ".claude" / "sessions"
    sess.mkdir(parents=True)
    pid = os.getpid()
    (sess / f"{pid}.json").write_text(json.dumps({"pid": pid, "sessionId": "S1", "name": "billing-tab",
                                                  "status": "busy", "bridgeSessionId": "session_old"}))
    fp_b = m.account_fp()
    fp_a = "a" * 16

    def state(acct):
        Path(os.environ["RELINK_STATE"]).write_text(json.dumps(
            {"S1": {"name": "billing-tab", "bridge": "session_old", "acct": acct, "at": 1}}))

    # linked_ok
    check("same name+bridge+account -> linked",
          m.linked_ok({"name": "x", "bridge": "b", "acct": fp_b}, "x", "b"))
    check("same name+bridge, other account -> NOT linked",
          not m.linked_ok({"name": "x", "bridge": "b", "acct": fp_a}, "x", "b"))
    check("no stored account (old entry) -> linked",
          m.linked_ok({"name": "x", "bridge": "b"}, "x", "b"))
    check("renamed -> NOT linked", not m.linked_ok({"name": "x", "bridge": "b", "acct": fp_b}, "y", "b"))
    check("no bridge -> NOT linked", not m.linked_ok({"name": "x", "bridge": "b", "acct": fp_b}, "x", None))

    # heal: the 2026-11-21 bug - account switched, bridge id unchanged in the session file
    state(fp_a)
    check("retired heal never relinks, even after an account switch", not run_heal(m, "S1"))
    state(fp_b)
    check("retired heal stays a no-op", not run_heal(m, "S1"))

    # plan: same rule for the manual sweep
    state(fp_a)
    m.runpane_bin = lambda: ""
    m.tty_of = lambda p: "/dev/ttysTEST"
    todo, skipped = m.plan(m.read_sessions(), {"/dev/ttysTEST"}, set())
    check("plan queues the old-account window", [w["name"] for w in todo] == ["billing-tab"])
    check("plan carries the old account for the reset notice", todo and todo[0]["prev_acct"] == fp_a)
    state(fp_b)
    todo, skipped = m.plan(m.read_sessions(), {"/dev/ttysTEST"}, set())
    check("plan skips a current-account window", not todo and skipped[0][1] == "already linked under this name")

with tempfile.TemporaryDirectory() as t:
    home = Path(t)
    m = load(home, "acct-damaged")
    sess = home / ".claude" / "sessions"
    sess.mkdir(parents=True, exist_ok=True)
    rec = {"pid": os.getpid(), "sessionId": "S9", "name": "teams-tab", "kind": "interactive"}
    # a shorter rewrite that left one byte of the old record behind
    (sess / "1.json").write_text(json.dumps(rec) + "}")
    (sess / "2.json").write_text("not json at all")
    err, real = io.StringIO(), sys.stderr
    sys.stderr = err
    try:
        names = [d.get("name") for d in m.read_sessions()]
    finally:
        sys.stderr = real
    check("a record with trailing junk still lists its window", names == ["teams-tab"])
    check("a record that cannot be read at all is reported, not dropped silently", "2.json" in err.getvalue())

    menu = "  Disconnect this session\n  Show QR code\n> Continue\n\n ↑/↓ to navigate · enter to select · esc to close"
    check("the Remote Control menu is recognized with its real footer", m.disconnect_menu_showing(menu))
    check("a capitalized footer still counts", m.disconnect_menu_showing(menu.replace("enter to", "Enter to")))
    check("a normal prompt is not the menu", not m.disconnect_menu_showing("> \n  ? for shortcuts"))
    check("the option quoted in chat is not the menu", not m.disconnect_menu_showing("it said Disconnect this session"))

    # The menu can take longer to draw than one poll: keep looking until it shows, then choose once.
    screens = ["> \n  ? for shortcuts", menu, menu]
    keys = []
    m.screen_text = lambda w: screens.pop(0)
    m.session = lambda pid: {"status": "idle", "bridgeSessionId": "session_old"}
    m.type_into = lambda w, text: keys.append(text) or True
    w = {"pid": 1, "name": "n", "tty": "/dev/ttys001", "panel": "", "state": "disconnecting", "t": 100.0,
         "old": "session_old", "result": "", "sid": ""}
    m.step(w, 104.0)
    check("no keys are sent while the menu is not on screen", keys == [])
    m.step(w, 107.0)
    check("Disconnect is chosen once the menu shows", len(keys) == 1)
    m.step(w, 110.0)
    check("Disconnect is not chosen a second time", len(keys) == 1)

print(f"\n{'all passed' if not fails else f'{fails} FAILED'}")
sys.exit(1 if fails else 0)
