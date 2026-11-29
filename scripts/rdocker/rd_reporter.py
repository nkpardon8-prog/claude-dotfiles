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
The daemon spawns it as job `reporter-update` once an hour (update_due(): the state file's ts, so a daemon reload
does not re-run it); `rdocker reporter-update [--force]` runs it now. Results -> STATE_PATH (status row) and
the `reporter-outdated` attention item (WARN in `rdocker status`) while any machine lags; rd_setup's status
shows summary().
"""
import concurrent.futures
import fcntl
import glob
import json
import os
import shlex
import shutil
import subprocess
import time

import rd_common
import rd_fleet

SRC = os.path.join(rd_common.HERE, "reporter", "rd-reporter.mjs")
STATE_PATH = os.path.join(rd_common.STATE_DIR, "reporter-update.json")
ATTENTION = "reporter-outdated"
EVERY_S = 3600
MARK = "RDR-INSTALL "
# Well above the installer's worst case (two 30 s checks, two restarts of up to 60 s, two start checks of up to
# 28 s with 5 s ps polls)
LOCAL_TIMEOUT_S = 600
SSH_TIMEOUT_S = 600
FINE = ("current", "newer", "installed", "none", "busy")   # busy: another client installs it right now

# Runs on the worker (sh -c, as its ssh user). The stage folder is ours and private (no link, nobody else can
# write it); each run gets its own folder in it (two agent Macs may update the same worker at once), removed
# when it ends; the file is written whole there before node sees it. A dropped ssh (HUP) does not stop the
# install (the installer also ignores it). node 22+ from PATH or the usual places (a non-login ssh PATH may lack
# mise / Homebrew).
REMOTE_SH = r'''set -eu
umask 077
trap '' HUP
d="$HOME/.local/state/rdocker/reporter-stage"
mkdir -p "$d"
[ -d "$d" ] && [ ! -L "$d" ] && [ -O "$d" ] || { echo "rd-reporter stage $d is not a private folder of ours" >&2; exit 65; }
chmod 700 "$d"
rm -f "$d/rd-reporter.mjs" "$d/rd-reporter.mjs.part"
t=$(mktemp -d "$d/run.XXXXXX")
trap 'rm -rf "$t"' EXIT
cat > "$t/rd-reporter.mjs"
node=
for n in "$(command -v node 2>/dev/null || true)" "$HOME/.local/share/mise/shims/node" /opt/homebrew/bin/node /usr/local/bin/node /usr/bin/node; do
  if [ -n "$n" ] && [ -x "$n" ] && "$n" -e 'process.exit(+process.versions.node.split(".")[0] >= 22 ? 0 : 1)' 2>/dev/null; then node=$n; break; fi
done
[ -n "$node" ] || { echo 'RDR-INSTALL {"status":"no-node"}'; exit 0; }
# One install per machine user at a time, across every agent Mac: an OS lock held for the whole run (perl keeps the
# locked file open across exec ($^F), so node holds it too and it lasts until the installer itself exits);
# busy = another client is updating this worker right now.
rc=0
/usr/bin/perl -e '$^F = 1 << 20; open(my $l, ">>", shift) or die "rd-reporter lock: $!\n";
  unless (flock($l, 6)) { print qq(RDR-INSTALL {"status":"busy"}\n); exit 0 }
  system(@ARGV); exit($? == -1 ? 70 : $? & 127 ? 70 : $? >> 8)' \
  "$HOME/.local/state/rdocker/reporter-install.lock" "$node" "$t/rd-reporter.mjs" --install-self --others "$@" || rc=$?
exit $rc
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


# The installer's lock (see rd-reporter.mjs self-update), shared with the ssh path's perl flock on a worker.
LOCK_REL = os.path.join(".local", "state", "rdocker", "reporter-install.lock")


def run_holding(cmd, fd, timeout):
    """rd_common.run, with the locked fd inherited by the child: the lock lasts as long as the installer."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, pass_fds=(fd,))
    except (OSError, subprocess.TimeoutExpired) as e:
        return 124, "", str(e)
    return p.returncode, p.stdout, p.stderr


def update_local(force=False, run=None):
    node = find_node()
    if node is None:
        return {"status": "no-node", "why": "no node 22+ on this Mac"}
    lock = os.path.join(rd_common.HOME, LOCK_REL)
    os.makedirs(os.path.dirname(lock), exist_ok=True)
    with open(lock, "a") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return {"status": "busy"}
        cmd = [node, SRC, "--install-self"] + (["--force"] if force else [])
        if run is None:
            return result_of(*run_holding(cmd, fh.fileno(), LOCAL_TIMEOUT_S))
        return result_of(*run(cmd, timeout=LOCAL_TIMEOUT_S))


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
        for o in r.get("others") or []:
            if o.get("current"):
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


def update_due(now, path=None):
    """Due once EVERY_S after the last run's ts (a missing, odd or future ts: due now)."""
    st = rd_common.load_json(path or STATE_PATH, {})
    ts = st.get("ts") if isinstance(st, dict) else None
    if isinstance(ts, bool) or not isinstance(ts, (int, float)):
        return True
    try:
        return not 0 <= now - float(ts) < EVERY_S
    except OverflowError:
        return True


def update_all(cfg=None, force=False, run=rd_common.run, fleet=None, now=None):
    """Local first (so a lent Mac's owner marker is fresh when its rd probe reads it), then every enabled
    worker in parallel. -> {name: result}; writes STATE_PATH and sets / clears the attention item."""
    now = time.time() if now is None else now
    prev = rd_common.load_json(STATE_PATH, {})
    prev = prev if isinstance(prev, dict) else {}
    rd_common.write_state(STATE_PATH, dict(prev, ts=now))   # due: once an hour
    with open(SRC, "rb") as f:
        data = f.read()
    results = {"local": update_local(force, None if run is rd_common.run else run)}
    workers = rd_fleet.workers(rd_fleet.load(cfg) if fleet is None else fleet)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(8, len(workers)))) as ex:
        futs = {m["name"]: ex.submit(update_remote, m, data, force, run) for m in workers}
        for name, fut in futs.items():
            try:
                results[name] = fut.result()
            except Exception as e:      # one worker's surprise must not lose the others' results
                results[name] = {"status": "failed", "why": repr(e)[:200]}
    # A result without an inventory (unreachable, busy, failed) keeps the other-user reporters the machine last
    # showed: an owner's lagging reporter on an offline lent Mac stays flagged. An empty list clears it.
    before = prev.get("results") if isinstance(prev.get("results"), dict) else {}
    for name, r in results.items():
        old = before.get(name)
        if "others" not in r and isinstance(old, dict) and old.get("others"):
            r["others"] = old["others"]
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
