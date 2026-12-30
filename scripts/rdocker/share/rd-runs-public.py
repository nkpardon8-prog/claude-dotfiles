#!/usr/bin/env python3
"""rd-runs-public: the pool user's last hour of ~/rr/log/runs.log, without private text, and how many runs
wait for a slot (~/rr/wait), for the Mac owner's reporter (reporter/rd-reporter.mjs), which cannot read
the pool user's files.

Runs as the pool user on a lent Mac (com.rdocker.runs-public); --once writes one time and exits.
Lines keep the runs.log format of rr_runner.pl run_log, but every line is rebuilt from matched fields
only: argv= is the class word, wt= / sha= are `-`, and no other field of the source line survives.
The wait file holds three numbers: waiting= (runs), age_s= (their mean wait, `-` when unknown), ts=.
Python 3.9, standard library.
"""
import os
import re
import stat
import sys
import time
from datetime import datetime

SOURCE = os.path.expanduser("~/rr/log/runs.log")
WAIT_DIR = os.path.expanduser("~/rr/wait")
OUT_DIR = "/Users/Shared/rdocker-runs"
EVERY_S = 30
KEEP_S = 3600
READ_MAX = 2 << 20
OUT_MAX = 256 << 10

LINE = re.compile(
    r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d{4}) repo=([A-Za-z0-9._-]{1,80}) wt=\S+ sha=\S+ "
    r"outcome=([a-z-]{1,24}(?: rc=\d{1,3})?|rc=\d{1,3}) prepare_s=(-|\d{1,7}(?:\.\d{1,3})?) cmd_s=(-|\d{1,7}(?:\.\d{1,3})?) "
    r"argv=[^\t]*(?:\t(.*))?$"
)
TAIL = {
    "run": re.compile(r"[A-Za-z0-9._-]{1,64}"),
    "cls": re.compile(r"[a-z]{1,16}"),
    "wait_s": re.compile(r"\d{1,7}(?:\.\d{1,3})?"),
}


def public_line(line, now):
    """The publishable form of one runs.log line, or None (unrecognised, or ended over KEEP_S ago)."""
    m = LINE.match(line)
    if not m:
        return None
    ended, repo, outcome, prepare_s, cmd_s, tail = m.groups()
    try:
        ts = datetime.strptime(ended, "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except ValueError:
        return None
    if now - ts > KEEP_S:
        return None
    fields = dict(kv.split("=", 1) for kv in (tail or "").split(" ") if "=" in kv)
    v = {k: fields[k] if rx.fullmatch(fields.get(k, "")) else "-" for k, rx in TAIL.items()}
    return "%s repo=%s wt=- sha=- outcome=%s prepare_s=%s cmd_s=%s argv=%s\trun=%s cls=%s wait_s=%s\n" % (
        ended, repo, outcome, prepare_s, cmd_s, v["cls"], v["run"], v["cls"], v["wait_s"])


def read_tail(path):
    """The last READ_MAX bytes of a regular file from a whole line on; "" when there is no such file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return ""
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("not a regular file: %s" % path)
        start = max(0, st.st_size - READ_MAX)
        f.seek(start)
        text = f.read(READ_MAX).decode("utf-8", "replace")
    return text[text.find("\n") + 1:] if start else text


def write_public(out_dir, name, text):
    # /Users/Shared is writable by everyone: only a real folder of our own is safe to write into
    try:
        os.mkdir(out_dir, 0o755)
    except FileExistsError:
        pass
    st = os.lstat(out_dir)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        raise OSError("%s is not a folder owned by this user" % out_dir)
    os.chmod(out_dir, 0o755)
    tmp = os.path.join(out_dir, ".%s.tmp" % name)
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "w") as f:
        os.fchmod(fd, 0o644)
        f.write(text)
    os.replace(tmp, os.path.join(out_dir, name))


def publish_runs(source=SOURCE, out_dir=OUT_DIR, now=None):
    now = time.time() if now is None else now
    # The live file is read first: a rotation between the two reads then repeats lines instead of losing them.
    current = read_tail(source)
    text = read_tail(source + ".1") + current
    # split("\n"), not splitlines(): argv may hold U+2028 and friends, which would fake a new line
    lines = list(dict.fromkeys(filter(None, (public_line(x, now) for x in text.split("\n")))))
    size = sum(map(len, lines))  # ASCII only, by the patterns above
    drop = 0
    while size > OUT_MAX:
        size -= len(lines[drop])
        drop += 1
    write_public(out_dir, "runs.log", "".join(lines[drop:]))


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def publish_wait(wait_dir=WAIT_DIR, out_dir=OUT_DIR, now=None):
    """The reporter's own rule (rd-reporter.mjs waitQueue): one file per waiting runner, named by its pid and
    starting with the epoch it began to wait; a file whose pid is gone is a leftover."""
    now = time.time() if now is None else now
    try:
        names = os.listdir(wait_dir)
    except FileNotFoundError:   # no run has ever waited here
        names = []
    waiting, ages = 0, []
    for name in names:
        if not re.fullmatch(r"[0-9]{1,9}", name) or not alive(int(name)):
            continue
        waiting += 1
        since = re.match(r"\d{1,12}(?:\.\d+)?", read_tail(os.path.join(wait_dir, name)))
        if since:
            ages.append(max(0, now - float(since.group())))
    write_public(out_dir, "wait", "waiting=%d\nage_s=%s\nts=%d\n" % (
        waiting, round(sum(ages) / len(ages)) if ages else "-", now))


def main(argv):
    if "--once" in argv:
        publish_runs()
        publish_wait()
        return
    while True:
        for publish in (publish_runs, publish_wait):
            try:
                publish()
            except OSError as e:
                print("rd-runs-public: %s" % e, file=sys.stderr, flush=True)
        time.sleep(EVERY_S)


if __name__ == "__main__":
    main(sys.argv[1:])
