"""rdocker rd_reporter: keep every machine's fleet reporter at this dotfiles copy's VERSION.

The installer is the reporter itself: `node reporter/rd-reporter.mjs --install-self` (see its self-update
section: version compare, never a downgrade, one attempt an hour per machine user, node --check, atomic
swap with one .bak, restart, rollback when the new one does not stay up). This module only CARRIES the
file, and only from the owner's own dotfiles (never from a URL or the dashboard):
  - this Mac: run it locally, as this user (the agent host's own reporter);
  - every enabled pool worker: ssh <alias>, the file on stdin, staged in the worker user's private
    ~/.local/state/rdocker/reporter-stage, run there with --others (rd's own reporter is updated; reporters
    other users run there - a lent Mac owner's, a control-only helper - are only reported, with the version
    their 1.8.1+ marker gives).
The daemon spawns it as job `reporter-update` once an hour (due(): the state file's ts, so a daemon reload
does not re-run it); `rdocker reporter-update [--force]` runs it now. Results -> STATE_PATH (status row) and
the `reporter-outdated` attention item (WARN in `rdocker status`) while any machine lags.
"""
import concurrent.futures
import glob
import json
import os
import shlex
import shutil
import time

import rd_common
import rd_fleet

SRC = os.path.join(rd_common.HERE, "reporter", "rd-reporter.mjs")
STATE_PATH = os.path.join(rd_common.STATE_DIR, "reporter-update.json")
ATTENTION = "reporter-outdated"
EVERY_S = 3600
MARK = "RDR-INSTALL "
LOCAL_TIMEOUT_S = 120
SSH_TIMEOUT_S = 150
FINE = ("current", "newer", "installed", "none", "busy")   # busy: another client installs it right now

# Runs on the worker (sh -c, as its ssh user). The stage folder is ours and private (no link, nobody else
# can write it), the file is written whole before it is renamed into place; node 22+ from PATH or the usual
# places (a non-login ssh PATH may lack mise / Homebrew).
REMOTE_SH = r'''set -eu
umask 077
d="$HOME/.local/state/rdocker/reporter-stage"
mkdir -p "$d"
[ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || { echo "rd-reporter stage $d is not a private folder of ours" >&2; exit 65; }
chmod 700 "$d"
f="$d/rd-reporter.mjs"
rm -f "$f.part"
cat > "$f.part"
mv -f "$f.part" "$f"
node=
for n in "$(command -v node 2>/dev/null || true)" "$HOME/.local/share/mise/shims/node" /opt/homebrew/bin/node /usr/local/bin/node /usr/bin/node; do
  if [ -n "$n" ] && [ -x "$n" ] && "$n" -e 'process.exit(+process.versions.node.split(".")[0] >= 22 ? 0 : 1)' 2>/dev/null; then node=$n; break; fi
done
[ -n "$node" ] || { echo 'RDR-INSTALL {"status":"no-node"}'; exit 0; }
exec "$node" "$f" --install-self --others "$@"
'''


def remote_command(force=False):
    return "sh -c %s rdr%s" % (shlex.quote(REMOTE_SH), " --force" if force else "")


def find_node():
    """node 22+ for the local run (the daemon's PATH is launchd's): PATH, Homebrew, mise, nvm."""
    cands = [shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node",
             os.path.expanduser("~/.local/share/mise/shims/node")]
    cands += sorted(glob.glob(os.path.expanduser("~/.nvm/versions/node/v*/bin/node")), reverse=True)
    for n in cands:
        if n and os.access(n, os.X_OK):
            rc, out, _ = rd_common.run([n, "-e", "process.stdout.write(process.versions.node)"], timeout=10)
            if rc == 0 and out.split(".")[0].isdigit() and int(out.split(".")[0]) >= 22:
                return n
    return None


def parse_result(out):
    """The installer's last INSTALL_MARK line -> dict, else None (ssh failed, no node, noise only)."""
    for line in reversed((out or "").splitlines()):
        if line.startswith(MARK):
            try:
                r = json.loads(line[len(MARK):])
            except ValueError:
                return None
            return r if isinstance(r, dict) and isinstance(r.get("status"), str) else None
    return None


def result_of(rc, out, err):
    r = parse_result(out)
    if r is not None:
        return r
    why = (err or out or "").strip().splitlines()
    return {"status": "unreachable" if rc == 255 else "failed",
            "why": "rc=%s%s" % (rc, (": " + why[-1][:200]) if why else "")}


def update_local(force=False, run=rd_common.run):
    node = find_node()
    if node is None:
        return {"status": "no-node", "why": "no node 22+ on this Mac"}
    return result_of(*run([node, SRC, "--install-self"] + (["--force"] if force else []), timeout=LOCAL_TIMEOUT_S))


def update_remote(m, data, force=False, run=rd_common.run):
    if not m.get("alias"):
        return {"status": "unreachable", "why": "no ssh alias in fleet.json"}
    return result_of(*run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", m["alias"],
                           remote_command(force)], timeout=SSH_TIMEOUT_S, input_=data))


def kind_word(kind):
    return {"stats": "owner", "ctl": "helper"}.get(kind, "owner|helper")


def problems(results):
    """{machine: result} -> one line per reporter that lags (never for an unreachable machine)."""
    out = []
    for name in sorted(results):
        r = results[name]
        st = r.get("status")
        if st not in FINE and st != "unreachable":
            out.append("%s: reporter %s, update %s%s" % (name, r.get("have") or "?", st,
                                                       " (%s)" % r["why"] if r.get("why") else ""))
        want = r.get("want")
        for o in r.get("others") or []:
            if o.get("version") and want and o["version"] == want:
                continue
            out.append("%s: %s's reporter is %s; it runs as another user, so update it with "
                       "reporter/share-control-remote.sh <workspace> %s %s"
                       % (name, o.get("user", "?"), o.get("version") or "older than 1.8.1 (no version marker)",
                          kind_word(o.get("kind")), name))
    return out


def summary(results):
    """'1.8.1: local, hp, mini-a; none: airm4; unreachable: ethanair' (each machine's installed version or state)."""
    groups = {}
    for name in sorted(results):
        r = results[name]
        st = r.get("status")
        v = r.get("want") if st in ("current", "installed") else r.get("have") if st == "newer" else st
        groups.setdefault(v or "?", []).append(name)
    return "; ".join("%s: %s" % (k, ", ".join(v)) for k, v in sorted(groups.items()))


def due(now, path=None):
    st = rd_common.load_json(path or STATE_PATH, {})
    ts = st.get("ts") if isinstance(st, dict) else None
    return not isinstance(ts, (int, float)) or not 0 <= now - ts < EVERY_S


def update_all(cfg=None, force=False, run=rd_common.run, fleet=None, now=None):
    """Local first (so a lent Mac's owner marker is fresh when its rd probe reads it), then every enabled
    worker in parallel. -> {name: result}; writes STATE_PATH and sets / clears the attention item."""
    now = time.time() if now is None else now
    rd_common.write_state(STATE_PATH, dict(rd_common.load_json(STATE_PATH, {}) or {}, ts=now))
    with open(SRC, "rb") as f:
        data = f.read()
    results = {"local": update_local(force, run)}
    workers = rd_fleet.workers(rd_fleet.load(cfg) if fleet is None else fleet)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(workers)))) as ex:
        futs = {m["name"]: ex.submit(update_remote, m, data, force, run) for m in workers}
        for name, fut in futs.items():
            try:
                results[name] = fut.result()
            except Exception as e:      # one worker's surprise must not lose the others' results
                results[name] = {"status": "failed", "why": repr(e)[:200]}
    probs = problems(results)
    rd_common.write_state(STATE_PATH, {"ts": now, "done": time.time(), "results": results, "problems": probs})
    for name, r in sorted(results.items()):
        if r.get("status") in ("installed", "rolled-back", "refused", "failed"):
            rd_common.log("reporter-update %s: %s %s -> %s%s" % (name, r["status"], r.get("have"), r.get("want"),
                                                                 " (%s)" % r["why"] if r.get("why") else ""))
    if probs:
        rd_common.attention_set(ATTENTION, "fleet reporter behind: " + "; ".join(probs))
    else:
        rd_common.attention_clear(ATTENTION)
    return results


def status_row(now):
    st = rd_common.load_json(STATE_PATH, None)
    if not isinstance(st, dict) or not isinstance(st.get("results"), dict):
        return (True, "fleet reporters", "not checked yet (the daemon checks hourly; now: rdocker reporter-update)")
    import rd_setup     # late: rd_setup imports this module
    return (True, "fleet reporters", "%s (checked %s)" % (summary(st["results"]),
                                                          rd_setup.ago(st.get("done") or st.get("ts") or now, now)))
