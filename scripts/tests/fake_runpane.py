#!/usr/bin/env python3
"""Fake `runpane` for tests: drives a TabModel kept in the JSON file named by FAKE_PANE_STATE. Logs every call
(argv joined) to FAKE_PANE_STATE + ".log"."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fake_tab_model import TabModel

state = os.environ["FAKE_PANE_STATE"]
with open(state + ".log", "a") as f:
    f.write(" ".join(sys.argv[1:]) + "\n")
m = TabModel.from_dict(json.load(open(state)))
a = sys.argv[1:]
if a[:1] == ["panels"] and a[1] == "screen":
    print(json.dumps({"ok": True, "text": m.render()}))
elif a[:1] == ["panels"] and a[1] == "input":
    if "--text" in a:
        m.type(a[a.index("--text") + 1])
    elif "--keys" in a and a[a.index("--keys") + 1] == "enter":
        m.enter()
    json.dump(m.to_dict(), open(state, "w"))
    print(json.dumps({"ok": True}))
else:
    sys.exit(2)
